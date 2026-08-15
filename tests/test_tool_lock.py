"""Regression tests for the structural tool lock on the Max-plan backend.

Background: `--allowedTools` is only an AUTO-APPROVE list — in headless
`claude -p`, tools NOT in it fall through to the CLI's default classifier,
which will auto-run "safe" Bash commands (whoami/hostname/echo). An adversarial
review empirically reproduced an *agent* running Bash despite a read-only
SAFE_TOOLS list. The fix makes the lock structural: brain.agent()/chat() pass
`--permission-mode manual` (deny-by-default) PLUS an explicit `--disallowedTools`
deny list. These tests assert that wiring so the lock can never silently regress.

No network / no quota: we stub Brain._cc and inspect the flags it receives.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_tool_lock -v
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import ymir.plugins.base
from ymir import capabilities as C
from ymir.brain import Brain, _AGENT_DENY, _BRIEF_DENY, _EXEC_DENY
from ymir.config import Config
from ymir.kernel.process import SAFE_TOOLS

HOME = os.path.realpath(os.path.expanduser("~"))

#: The owner's home CONTENT folders plus the iMessage attachment store — what
#: `capabilities._HOME_CONTENT` + `_ALWAYS_ROOTS` expand `~` into, i.e. every
#: photo and PDF ever texted to Ymir. No guest-facing call may carry these.
_OWNER_WORKSPACE = ("Desktop", "Documents", "Downloads", "Movies", "Music",
                    "Pictures", "Public", "Library/Messages/Attachments")


def _brain() -> Brain:
    # Config() defaults backend to "claude-code", so Brain.cc is True.
    return Brain(Config())


def _rooted_brain() -> Brain:
    """A brain whose confinement roots are the live shape: `~` expanded."""
    cfg = dataclasses.replace(
        Config(), extras={"autonomy": {"file_read_roots": ["~"]}})
    return Brain(cfg)


def _capture(brain: Brain) -> dict:
    """Replace Brain._cc with a stub that records the flags it was called with."""
    captured: dict = {}

    async def fake_cc(prompt, **kw):
        captured["prompt"] = prompt
        captured.update(kw)
        return "ok"

    brain._cc = fake_cc  # type: ignore[method-assign]
    return captured


class ToolLockTest(unittest.TestCase):
    # --- autonomous agents: hardest lock (no exec, no outbound WebFetch) ---

    def test_agent_enforces_manual_permission_mode(self):
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("research the best 4TB SSD deals"))
        self.assertEqual(cap.get("permission_mode"), "manual")

    def test_agent_disallows_exec_and_webfetch(self):
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("research something"))
        deny = cap.get("disallowed_tools", "")
        for tool in ("Bash", "Write", "Edit", "NotebookEdit", "Task", "WebFetch"):
            self.assertIn(tool, deny, f"{tool} must be in the agent deny list")

    def test_agent_allowlist_excludes_dangerous_tools(self):
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("research something"))
        allowed = cap.get("allowed_tools") or []
        self.assertIn("WebSearch", allowed)
        for tool in ("Bash", "Write", "Edit", "WebFetch"):
            self.assertNotIn(tool, allowed)

    def test_trusted_caller_keeps_webfetch_but_never_bash(self):
        # A trusted plugin brief (markets/worldbrief) allowlists WebFetch — it
        # stays usable; exec tools are still denied. Autonomous agents (no
        # WebFetch in their allowlist) get it denied via _AGENT_DENY above.
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("brief", tools=["Read", "Glob", "Grep", "WebSearch", "WebFetch"]))
        self.assertIn("WebFetch", cap.get("allowed_tools") or [])
        self.assertNotIn("WebFetch", cap.get("disallowed_tools", ""))
        self.assertIn("Bash", cap.get("disallowed_tools", ""))

    # --- user-driven chat: deny exec/write, may still browse ---

    def test_chat_enforces_manual_and_denies_exec(self):
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.chat("hey what's up"))
        self.assertEqual(cap.get("permission_mode"), "manual")
        deny = cap.get("disallowed_tools", "")
        for tool in ("Bash", "Write", "Edit", "NotebookEdit"):
            self.assertIn(tool, deny)

    def test_chat_browses_via_websearch_not_webfetch(self):
        # chat pairs native (home-scoped) Read with browsing, so it must browse
        # via WebSearch only — WebFetch (agent-chosen outbound GET) would close
        # the lethal trifecta. WebFetch is allowlist-absent AND deny-listed.
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.chat("summarize this page"))
        allowed = cap.get("allowed_tools") or []
        self.assertIn("WebSearch", allowed)
        self.assertIn("Read", allowed)
        self.assertNotIn("WebFetch", allowed)
        self.assertNotIn("Bash", allowed)
        self.assertIn("WebFetch", cap.get("disallowed_tools", ""))

    def test_chat_never_pairs_read_with_webfetch(self):
        # Regression for the lethal-trifecta finding: no user-driven path may
        # simultaneously allowlist native Read and WebFetch.
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.chat("hi"))
        allowed = cap.get("allowed_tools") or []
        self.assertFalse(
            "Read" in allowed and "WebFetch" in allowed,
            "Read + WebFetch must never be co-allowlisted on a user-driven agent",
        )

    # --- constants + kernel SAFE_TOOLS ---

    def test_deny_lists_cover_bash(self):
        self.assertIn("Bash", _EXEC_DENY)
        self.assertIn("Bash", _AGENT_DENY)
        self.assertIn("WebFetch", _AGENT_DENY)
        # _EXEC_DENY intentionally omits WebFetch so trusted briefs (markets/
        # worldbrief) that allowlist WebFetch-without-Read keep it; Read-paired
        # paths use _AGENT_DENY instead.
        self.assertNotIn("WebFetch", _EXEC_DENY)

    def test_brief_deny_names_every_local_read_including_ls(self):
        # The guest-brief posture. _AGENT_DENY names no read tool at all, so a
        # brief that asks for WebSearch alone used to leave every local read to
        # manual-mode fallthrough — and LS to nothing whatsoever.
        for tool in ("Bash", "WebFetch", "Read", "Glob", "Grep", "NotebookRead", "LS"):
            self.assertIn(tool, _BRIEF_DENY, f"_BRIEF_DENY must deny {tool}")

    def test_guest_brief_call_gets_the_brief_deny_not_the_agent_deny(self):
        # The traced live path: guestweb -> guestbrief._research ->
        # brain.agent(tools=["WebSearch"]).
        for who in ("guestbrief", "kinbrief"):
            with self.subTest(principal=who):
                b = _brain()
                cap = _capture(b)

                async def go():
                    with C.principal_scope(who):
                        await b.agent("brief me", tools=["WebSearch"],
                                      owner_facts=False)

                asyncio.run(go())
                self.assertEqual(cap.get("disallowed_tools"), _BRIEF_DENY)

    def test_owner_agent_paths_keep_the_agent_deny(self):
        # The brief lock must not spill onto principals that legitimately hold
        # the read leg: `chat` (owner), the kernel, and an unscoped <core> call.
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("research something"))
        self.assertEqual(cap.get("disallowed_tools"), _AGENT_DENY)
        for who in ("chat", C.KERNEL_PRINCIPAL):
            with self.subTest(principal=who):
                b = _brain()
                cap = _capture(b)

                async def go():
                    with C.principal_scope(who):
                        await b.agent("x", tools=["Read", "Glob", "Grep", "WebSearch"])

                asyncio.run(go())
                self.assertEqual(cap.get("disallowed_tools"), _AGENT_DENY)

    def test_a_webfetch_brief_still_keeps_webfetch(self):
        # markets/worldbrief hold `network`: the brief lock must not select a
        # deny list that kills the one tool they exist to use.
        b = _brain()
        cap = _capture(b)

        async def go():
            with C.principal_scope("worldbrief"):
                await b.agent("brief", tools=["WebSearch", "WebFetch"])

        asyncio.run(go())
        self.assertEqual(cap.get("disallowed_tools"), _EXEC_DENY)
        self.assertIn("WebFetch", cap.get("allowed_tools") or [])

    def test_kernel_safe_tools_are_readonly(self):
        self.assertIn("WebSearch", SAFE_TOOLS)
        for tool in ("Bash", "Write", "Edit", "WebFetch"):
            self.assertNotIn(tool, SAFE_TOOLS)

    # --- judge(): no tools at all (embeds untrusted judged text) ---

    def test_judge_denies_every_tool(self):
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.judge("is this claim true?"))
        self.assertEqual(cap.get("permission_mode"), "manual")
        deny = cap.get("disallowed_tools", "")
        for tool in ("Bash", "Write", "Edit", "WebFetch", "WebSearch", "Read", "Glob", "Grep"):
            self.assertIn(tool, deny, f"judge must deny {tool}")
        # no allowlist at all → manual mode + full deny = nothing can run
        self.assertFalse(cap.get("allowed_tools"))

    def test_allowlisting_bash_still_denies_it(self):
        # Even if a caller mistakenly allowlists Bash, the deny list wins —
        # --allowedTools is only auto-approve; --disallowedTools is the lock.
        b = _brain()
        cap = _capture(b)
        asyncio.run(b.agent("do it", tools=["Read", "Bash"]))
        self.assertIn("Bash", cap.get("disallowed_tools", ""))


# --------------------------------------------------------------------------- #
# The LS hole — asserted on the ARGV, per principal.
#
# `LS` is a local-read tool (capabilities._TOOL_CAP classes it as PRIVATE_DATA)
# that no caller ever asks for, which is exactly why it went uncovered: it is
# absent from SCOPED_READ_TOOLS (so it never gets a path rule), and it used to
# be absent from plan_call's bare capability denies too. On the in-chat guest
# brief — the one guest-reachable path that runs a real agent tool loop — that
# left it blocked by NOTHING while the same call carried an --add-dir workspace
# over the owner's home content folders and ~/Library/Messages/Attachments.
#
# These tests answer, for each principal, the question the audit asked: "is LS
# blocked by an explicit rule ANYWHERE in this invocation?"
# --------------------------------------------------------------------------- #


def _argv(coro_factory) -> list[str]:
    """The real command line `brain._cc` builds — subprocess stubbed out."""
    seen: dict = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return (json.dumps({"result": "ok"}).encode(), b"")

    async def fake_exec(*cmd, **kw):
        seen["cmd"] = list(cmd)
        return _Proc()

    with mock.patch("ymir.brain._find_claude", return_value="/bin/true"), \
         mock.patch("asyncio.create_subprocess_exec", fake_exec):
        asyncio.run(coro_factory())
    return seen["cmd"]


def _flag(cmd: list[str], name: str):
    return cmd[cmd.index(name) + 1] if name in cmd else None


def _add_dirs(cmd: list[str]) -> list[str]:
    if "--add-dir" not in cmd:
        return []
    out = []
    for arg in cmd[cmd.index("--add-dir") + 1:]:
        if arg.startswith("--"):
            break
        out.append(arg)
    return out


def _blocked_by_an_explicit_rule(cmd: list[str], tool: str) -> bool:
    """True if `tool` is denied WHOLESALE by name anywhere in the argv —
    `--disallowedTools`, or a bare entry in `--settings` permissions.deny.

    Two things it deliberately does not count. "Absent from --allowedTools" is
    the manual-mode fallthrough this whole module exists to refuse. And a
    path-scoped deny (`Read(//~/.ssh/**)`) narrows a grant rather than removing
    the tool, so it is not a block either — which is also why LS, a tool that
    gets no path rules at all, had nothing standing behind it.
    """
    if tool in [t.strip() for t in (_flag(cmd, "--disallowedTools") or "").split(",")]:
        return True
    raw = _flag(cmd, "--settings")
    if raw:
        if tool in json.loads(raw).get("permissions", {}).get("deny", []):
            return True
    return False


def _owner_workspace_dirs(cmd: list[str]) -> list[str]:
    wanted = {os.path.realpath(os.path.join(HOME, rel)) for rel in _OWNER_WORKSPACE}
    return [d for d in _add_dirs(cmd) if os.path.realpath(d) in wanted]


class GuestReachableLockTest(unittest.TestCase):
    """Every guest-reachable call site, checked on the command line itself."""

    def setUp(self):
        C.reset_cache()

    tearDown = setUp

    def _sites(self, b: Brain):
        def brief(name):
            async def go():
                with C.principal_scope(name):
                    await b.agent("brief me", tools=["WebSearch"], owner_facts=False)
            return go

        return {
            "guestbrief": brief("guestbrief"),
            "kinbrief": brief("kinbrief"),
            "guest": lambda: b.guest_chat("hey"),
            "trusted_guest": lambda: b.trusted_guest_chat("hey"),
        }

    def test_every_guest_reachable_call_blocks_every_local_read(self):
        b = _rooted_brain()
        for who, factory in self._sites(b).items():
            cmd = _argv(factory)
            for tool in ("Read", "Glob", "Grep", "NotebookRead", "LS"):
                with self.subTest(principal=who, tool=tool):
                    self.assertTrue(
                        _blocked_by_an_explicit_rule(cmd, tool),
                        f"{who}: {tool} is blocked by no explicit rule — it rests"
                        " on manual-mode fallthrough alone",
                    )

    def test_no_guest_reachable_call_carries_the_owners_workspace(self):
        # The MEDIUM leg: caps decided the deny rules but never the workspace,
        # so even a plain guest message shipped --add-dir over ~/Documents &
        # friends. Claude Code also discovers context files (a CLAUDE.md in
        # ~/Documents) inside added directories.
        b = _rooted_brain()
        for who, factory in self._sites(b).items():
            with self.subTest(principal=who):
                cmd = _argv(factory)
                self.assertEqual(
                    _owner_workspace_dirs(cmd), [],
                    f"{who} carries --add-dir over the owner's content folders",
                )

    def test_the_owner_workspace_is_unchanged_on_owner_paths(self):
        # The other half of the split: gating the workspace must not cost the
        # owner the reads his own chat depends on.
        #
        # `~` expands to the content folders that EXIST, so on a bare account
        # with no Desktop or Documents there is no workspace to assert on and
        # this would fail for a reason that has nothing to do with the lock.
        # Skipped there rather than failed. The half that matters for security
        # is test_no_guest_reachable_call_carries_the_owner_workspace above,
        # which asserts an ABSENCE and therefore holds everywhere.
        if not any(os.path.isdir(os.path.join(HOME, rel))
                   for rel in _OWNER_WORKSPACE):
            self.skipTest("no owner content folders under HOME; nothing to "
                          "expand `~` into on this account")
        b = _rooted_brain()

        async def scoped_chat():
            with C.principal_scope("chat"):
                await b.chat("read my notes")

        for label, factory in (("chat", scoped_chat),
                               ("<core>", lambda: b.chat("read my notes"))):
            with self.subTest(principal=label):
                cmd = _argv(factory)
                self.assertTrue(
                    _owner_workspace_dirs(cmd),
                    f"{label} lost its --add-dir workspace",
                )
                self.assertFalse(_blocked_by_an_explicit_rule(cmd, "Read"))


class PrincipalReadDenyTest(unittest.TestCase):
    """Manifest-wide: no principal without the read leg may skip a read deny."""

    def setUp(self):
        C.reset_cache()

    tearDown = setUp

    def test_every_principal_without_private_data_bare_denies_every_read_tool(self):
        cfg = dataclasses.replace(
            Config(), extras={"autonomy": {"file_read_roots": ["~"]}})
        checked = 0
        for name in sorted(C.MANIFEST):
            caps = C.profile(name)
            if C.PRIVATE_DATA in caps:
                continue
            plan = C.plan_call(["WebSearch"], cfg, C.Principal(name))
            deny = json.loads(plan.settings)["permissions"]["deny"]
            for tool in ("Read", "Glob", "Grep", "NotebookRead", "LS"):
                with self.subTest(principal=name, tool=tool):
                    self.assertIn(tool, deny)
            with self.subTest(principal=name, check="workspace"):
                self.assertEqual(plan.add_dirs, ())
            checked += 1
        self.assertGreater(checked, 10, "manifest scan found suspiciously few")

    def test_ls_never_gets_a_scoped_allow_rule(self):
        # LS is denied by NAME, never re-granted per root: putting it in
        # SCOPED_READ_TOOLS would mint an `LS(//root/**)` ALLOW rule for every
        # root and trade the deny for a grant.
        self.assertNotIn("LS", C.SCOPED_READ_TOOLS)
        self.assertIn("LS", C.BARE_READ_DENIES)
        cfg = dataclasses.replace(
            Config(), extras={"autonomy": {"file_read_roots": ["~"]}})
        for who in ("chat", "guestbrief", C.KERNEL_PRINCIPAL):
            plan = C.plan_call(["Read", "Glob", "Grep", "LS", "WebSearch"],
                               cfg, C.Principal(who))
            allow = json.loads(plan.settings)["permissions"]["allow"]
            with self.subTest(principal=who):
                self.assertFalse([r for r in allow if r.startswith("LS")])
                self.assertNotIn("LS", plan.allowed)


# --------------------------------------------------------------------------- #
# Plugin call-site scan — the guard the assignment_helper hole slipped past.
#
# brain.agent picks its deny list from the ALLOWLIST it is handed: if a caller
# includes "WebFetch", brain selects _EXEC_DENY (WebFetch stays usable), so a
# call site that passes BOTH a local-read tool and WebFetch quietly re-opens
# the lethal trifecta (private files + untrusted content + agent-chosen
# outbound GET) with no per-call assertion to stop it. The tests above only
# exercise brain defaults — they cannot see what tools= lists plugins pass.
# So: statically scan every plugin source for tools=[...] keyword arguments
# (resolving simple module-level list constants like `_TOOLS = [...]`) and
# fail on any list that pairs a local-read tool with WebFetch.
# --------------------------------------------------------------------------- #

# LS belongs here for the same reason it belongs in every deny list: it is a
# local-read tool (capabilities._TOOL_CAP → PRIVATE_DATA), so a call site that
# paired it with WebFetch would close the trifecta exactly as Read would. It was
# missing, and the scan was therefore blind to that shape.
_LOCAL_READ_TOOLS = {"Read", "Glob", "Grep", "NotebookRead", "LS"}


def _module_str_lists(tree: ast.Module) -> dict:
    """Module-level `NAME = ["str", ...]` assignments (incl. annotated)."""
    consts: dict = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
            value = node.value
        else:
            continue
        if not (isinstance(value, ast.List) and value.elts and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str)
            for e in value.elts
        )):
            continue
        for t in targets:
            consts[t.id] = [e.value for e in value.elts]
    return consts


def _tools_call_sites(tree: ast.Module) -> list:
    """Every `tools=` keyword argument that is (or resolves to) a list of
    string literals → [(lineno, [tool, ...]), ...]."""
    consts = _module_str_lists(tree)
    sites: list = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for kw in node.keywords:
            if kw.arg != "tools":
                continue
            v = kw.value
            if isinstance(v, ast.List) and all(
                isinstance(e, ast.Constant) and isinstance(e.value, str)
                for e in v.elts
            ):
                sites.append((node.lineno, [e.value for e in v.elts]))
            elif isinstance(v, ast.Name) and v.id in consts:
                sites.append((node.lineno, consts[v.id]))
    return sites


class PluginCallSiteScanTest(unittest.TestCase):
    """No plugin call site may pass a local-read tool AND WebFetch together."""

    plugins_dir = Path(ymir.plugins.base.__file__).resolve().parent

    def test_scanner_sees_real_call_sites(self):
        # Sanity: the scan must actually find tools= lists across the plugin
        # tree, or a silent parse/lookup regression would make the guard pass
        # vacuously.
        total = 0
        for py in sorted(self.plugins_dir.glob("*.py")):
            tree = ast.parse(py.read_text(), filename=str(py))
            total += len(_tools_call_sites(tree))
        self.assertGreaterEqual(
            total, 5, "plugin tools= call-site scan found suspiciously few sites"
        )

    def test_no_plugin_pairs_local_read_with_webfetch(self):
        offenders = []
        for py in sorted(self.plugins_dir.glob("*.py")):
            tree = ast.parse(py.read_text(), filename=str(py))
            for lineno, tools in _tools_call_sites(tree):
                reads = _LOCAL_READ_TOOLS.intersection(tools)
                if reads and "WebFetch" in tools:
                    offenders.append(
                        f"{py.name}:{lineno} pairs {sorted(reads)} with WebFetch"
                        f" (tools={tools})"
                    )
        self.assertFalse(
            offenders,
            "Lethal-trifecta call site(s): a tools=[...] list passes a"
            " local-read tool together with WebFetch, so brain.agent selects"
            " _EXEC_DENY and both run in one loop. Drop one leg (browse via"
            " WebSearch, or go read-only):\n  " + "\n  ".join(offenders),
        )

    def test_scanner_resolves_module_level_constants(self):
        # The worldbrief/career/igrowth pattern is `_TOOLS = [...]` passed as
        # `tools=_TOOLS` — the scanner must resolve it, not skip it.
        tree = ast.parse(
            "_TOOLS = [\"Read\", \"WebFetch\"]\n"
            "async def f(brain):\n"
            "    await brain.agent(\"p\", tools=_TOOLS)\n"
        )
        sites = _tools_call_sites(tree)
        self.assertEqual(len(sites), 1)
        self.assertEqual(sites[0][1], ["Read", "WebFetch"])

    def test_scanner_catches_the_original_hole(self):
        # Regression fixture: the exact assignment_helper call shape that
        # re-opened the trifecta must be flagged by the same predicate the
        # real scan uses.
        tree = ast.parse(
            "async def f(ctx):\n"
            "    await ctx.brain.agent(\n"
            "        \"p\", system=\"s\",\n"
            "        tools=[\"WebSearch\", \"WebFetch\", \"Read\", \"Write\"],\n"
            "    )\n"
        )
        sites = _tools_call_sites(tree)
        self.assertEqual(len(sites), 1)
        tools = sites[0][1]
        self.assertTrue(_LOCAL_READ_TOOLS.intersection(tools) and "WebFetch" in tools)


# --------------------------------------------------------------------------- #
# Reply-channel-only modules: no brain call sites, at any depth.
#
# Capability principals resolve per MODULE of the plugin CLASS (plugins/base.py
# binds the module basename around every coroutine the class defines), and
# helper code imported from a sibling plugin module runs under the CALLER's
# principal: the ContextVar bound around the calling plugin's coroutine
# outranks the stack walk. So a brain call added to a shared helper inside a
# module whose MANIFEST entry is (REPLY_CHANNEL,) or narrower would not run
# with that narrow entry at all; it would silently run with whatever powers
# the importing plugin holds. The one posture that cannot drift that way is
# "the module contains no brain call site whatsoever", and this scan pins it.
# --------------------------------------------------------------------------- #

#: Modules that hold a (REPLY_CHANNEL,) entry and still call the brain from
#: their OWN plugin path. Verified at pin time: every one of these call sites
#: is toolless on the live backend (tools=[] on the agent calls; the chat
#: calls' requested tools are stripped to nothing by the capability gate), so
#: the narrow entry is enforced, not bypassed. Do not add a name here to quiet
#: the scan; give the module a real MANIFEST entry instead.
_REPLY_ONLY_BRAIN_CALLERS = frozenset(
    {"almanac", "biz", "facts", "lifeplan", "litreview", "rollups"}
)


def _brain_call_sites(tree: ast.Module) -> list[int]:
    """Line numbers of every call made THROUGH a `brain` attribute chain, at
    any nesting depth: `ctx.brain.chat(...)`, `self.ctx.brain.agent(...)`,
    `brain.judge(...)`, `ctx.brain.cfg.anything(...)`."""
    sites: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        link = node.func.value
        while isinstance(link, ast.Attribute):
            if link.attr == "brain":
                sites.append(node.lineno)
                break
            link = link.value
        else:
            if isinstance(link, ast.Name) and link.id == "brain":
                sites.append(node.lineno)
    return sites


class ReplyChannelModuleScanTest(unittest.TestCase):
    """A reply-channel-only manifest entry means: no brain call sites at all."""

    plugins_dir = Path(ymir.plugins.base.__file__).resolve().parent

    def _narrow_modules(self) -> dict:
        """principal -> plugin file, for every MANIFEST entry that is
        (REPLY_CHANNEL,) or narrower AND names a real plugin module (the
        guest/kernel principals have no file and are out of scope)."""
        out = {}
        for name, caps in C.MANIFEST.items():
            if set(caps) <= {C.REPLY_CHANNEL}:
                py = self.plugins_dir / f"{name}.py"
                if py.is_file():
                    out[name] = py
        return out

    def test_no_brain_call_site_in_reply_channel_only_modules(self):
        offenders = []
        checked = 0
        for name, py in sorted(self._narrow_modules().items()):
            if name in _REPLY_ONLY_BRAIN_CALLERS:
                continue
            checked += 1
            tree = ast.parse(py.read_text(), filename=str(py))
            offenders += [f"{py.name}:{n}" for n in _brain_call_sites(tree)]
        self.assertGreater(
            checked, 10, "reply-channel module scan found suspiciously few"
        )
        self.assertFalse(
            offenders,
            "brain call site(s) in reply-channel-only module(s). If another"
            " plugin ever imports the enclosing helper, the call runs under"
            " the CALLER's principal (base.py binds principals per plugin"
            " module), so the narrow manifest entry would not confine it."
            " Give the module a real MANIFEST entry:\n  "
            + "\n  ".join(offenders),
        )

    def test_the_exemption_list_stays_exact(self):
        # Each exempted name must still hold a reply-channel-or-narrower entry
        # AND still contain a brain call site; a stale exemption is a blind
        # spot the main scan can no longer see, so it fails here instead.
        narrow = self._narrow_modules()
        for name in sorted(_REPLY_ONLY_BRAIN_CALLERS):
            with self.subTest(module=name):
                self.assertIn(
                    name, narrow,
                    f"{name} no longer holds a reply-channel-only entry;"
                    " remove it from _REPLY_ONLY_BRAIN_CALLERS",
                )
                tree = ast.parse(
                    narrow[name].read_text(), filename=str(narrow[name])
                )
                self.assertTrue(
                    _brain_call_sites(tree),
                    f"{name} no longer calls the brain;"
                    " remove it from _REPLY_ONLY_BRAIN_CALLERS",
                )

    def test_scanner_flags_a_brain_call_inside_a_nested_helper(self):
        # The drift shape the scan exists for: a sibling-importable helper
        # growing a brain call, buried one function deep.
        tree = ast.parse(
            "async def summarize(ctx, text):\n"
            "    async def inner():\n"
            "        return await ctx.brain.chat(text)\n"
            "    return await inner()\n"
        )
        self.assertEqual(len(_brain_call_sites(tree)), 1)

    def test_scanner_sees_deep_chains_and_bare_names(self):
        tree = ast.parse(
            "async def f(self, brain):\n"
            "    await self.ctx.brain.agent(\"p\")\n"
            "    await brain.judge(\"q\")\n"
            "    print(\"clean\")\n"
        )
        self.assertEqual(len(_brain_call_sites(tree)), 2)


if __name__ == "__main__":
    unittest.main()
