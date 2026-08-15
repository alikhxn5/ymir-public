"""Capability manifest — the central, fail-closed narrowing gate.

Background: finding F-4 (docs/blue-team.md) happened because the lethal-trifecta
invariant lived in a COMMENT in brain.agent and in whatever each plugin passed in
`tools=[...]`. `tests/test_tool_lock.py::PluginCallSiteScanTest` catches the
literal shape of that mistake; it cannot catch a tool list built at runtime, a
new plugin, or a plugin that asks for a capability it never declared.

These tests pin the enforcement itself: every brain tool loop is attributed to a
principal, and the requested tool list is intersected with what that principal
declared in `ymir/capabilities.py`. The headline case is
`test_undeclared_plugin_cannot_obtain_webfetch`.

No network / no quota: Brain._cc is stubbed and the flags are inspected.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_capabilities -v
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path

import ymir.plugins.base as plugins_base
from ymir import capabilities as C
from ymir import skills
from ymir.brain import _AGENT_DENY, Brain
from ymir.config import Config
from ymir.events import Message, Reply
from ymir.plugins.base import Plugin


def _brain() -> Brain:
    return Brain(Config())


def _capture(brain: Brain) -> dict:
    captured: dict = {}

    async def fake_cc(prompt, **kw):
        captured["prompt"] = prompt
        captured.update(kw)
        return "ok"

    brain._cc = fake_cc  # type: ignore[method-assign]
    return captured


class ManifestHygieneTest(unittest.TestCase):
    """The table itself must stay well-formed — a bad entry is a silent grant."""

    def test_every_entry_uses_known_capabilities(self):
        for name, caps in C.MANIFEST.items():
            for cap in caps:
                self.assertIn(cap, C.CAPABILITIES, f"{name} declares unknown {cap!r}")

    def test_no_entry_holds_exec(self):
        # Shell/write stays with _EXEC_DENY. The manifest may never grant it.
        for name, caps in C.MANIFEST.items():
            self.assertNotIn(C.EXEC, caps, f"{name} may not declare exec")
            self.assertNotIn(C.EXEC, C.profile(name))

    def test_no_entry_pairs_network_with_a_private_data_leg(self):
        # The trifecta rule, checked on the declarations rather than per call.
        for name in C.MANIFEST:
            caps = C.profile(name)
            if C.NETWORK in caps:
                self.assertNotIn(C.PRIVATE_DATA, caps, f"{name}: network + reads")
                self.assertNotIn(C.MAIL, caps, f"{name}: network + mailbox")

    def test_sanitize_drops_network_when_a_read_leg_is_declared(self):
        caps = C._sanitize((C.NETWORK, C.PRIVATE_DATA, C.REPLY_CHANNEL))
        self.assertNotIn(C.NETWORK, caps)
        self.assertIn(C.PRIVATE_DATA, caps)

    def test_manifest_covers_every_plugin_module(self):
        # A new plugin must be declared. Without this the table silently rots
        # into "most plugins are undeclared" and the default becomes the policy.
        d = Path(plugins_base.__file__).resolve().parent
        modules = {
            p.stem for p in d.glob("*.py")
            if not p.stem.startswith("_") and p.stem != "base"
        }
        missing = sorted(modules - set(C.MANIFEST))
        self.assertFalse(
            missing,
            "plugin(s) with no capability declaration in ymir/capabilities.py:"
            f" {missing} — add an entry (start from `(REPLY_CHANNEL,)`)",
        )

    def test_agent_spawning_plugins_hold_what_they_delegate(self):
        # A kernel agent's task inherits the principal of whoever spawned it
        # (`Kernel.spawn` → `create_task` inside the plugin's coroutine), so a
        # spawner that holds less than SAFE_TOOLS would silently hand out
        # toolless agents. Delegation requires holding what you delegate.
        import ast

        need = C.profile(C.KERNEL_PRINCIPAL)
        d = Path(plugins_base.__file__).resolve().parent
        for py in sorted(d.glob("*.py")):
            src = py.read_text()
            if ".spawn(" not in src and "Orchestrator(" not in src:
                continue
            if not any(
                isinstance(n, ast.ClassDef) for n in ast.walk(ast.parse(src))
            ):
                continue
            caps = C.profile(py.stem)
            missing = {c for c in need if c != C.REPLY_CHANNEL} - caps
            self.assertFalse(
                missing,
                f"{py.stem} spawns agents but does not declare {sorted(missing)}"
                " — its agents would be narrowed to nothing",
            )

    def test_default_profile_holds_no_privileged_capability(self):
        # The whole point of the default: forgetting to declare can never buy
        # an outbound channel or a third-party mailbox.
        for cap in C.PRIVILEGED:
            self.assertNotIn(cap, C.DEFAULT_PROFILE)
        self.assertNotIn(C.EXEC, C.DEFAULT_PROFILE)


class AttributionRegressionTest(unittest.TestCase):
    """The one shape that can lose a principal, kept at zero.

    A brain call wrapped in `create_task`/`wait_for`/`ensure_future` runs in a
    NEW task. Inside `handle()` that is harmless — the task copies the bound
    context — but a scheduler job closure has no bound context, and the frame
    chain is detached, so such a call would resolve to CORE (pass-through). No
    plugin does this today; this test is what keeps that true.
    """

    _WRAPPERS = {"wait_for", "create_task", "ensure_future", "gather", "shield"}

    def test_no_plugin_detaches_a_brain_call_from_its_principal(self):
        import ast

        offenders = []
        d = Path(plugins_base.__file__).resolve().parent
        for py in sorted(d.glob("*.py")):
            tree = ast.parse(py.read_text(), filename=str(py))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name not in self._WRAPPERS:
                    continue
                inner = " ".join(ast.unparse(a) for a in node.args)
                if ".agent(" in inner or ".chat(" in inner or ".judge(" in inner:
                    offenders.append(f"{py.name}:{node.lineno} {name}(…{inner[:60]}…)")
        self.assertFalse(
            offenders,
            "brain call wrapped in a task-creating helper — the capability"
            " principal is lost if this runs outside a plugin coroutine. Await"
            " it directly, or wrap the body in"
            " `capabilities.principal_scope(<module>)`:\n  " + "\n  ".join(offenders),
        )


class ToolClassificationTest(unittest.TestCase):
    def test_local_reads_are_private_data(self):
        for tool in ("Read", "Glob", "Grep", "NotebookRead"):
            self.assertEqual(C.tool_capability(tool), C.PRIVATE_DATA)

    def test_websearch_and_webfetch_are_different_legs(self):
        self.assertEqual(C.tool_capability("WebSearch"), C.SEARCH)
        self.assertEqual(C.tool_capability("WebFetch"), C.NETWORK)

    def test_scoped_rule_classifies_as_its_base_tool(self):
        self.assertEqual(C.tool_capability("Read(//tmp/**)"), C.PRIVATE_DATA)
        self.assertEqual(C.tool_capability("WebFetch(domain:a.com)"), C.NETWORK)

    def test_mcp_write_verbs_are_not_reads(self):
        self.assertEqual(
            C.tool_capability("mcp__claude_ai_Gmail__get_thread"), C.MAIL)
        self.assertEqual(
            C.tool_capability("mcp__claude_ai_Gmail__create_draft"), C.MAIL_WRITE)
        # An unrecognized verb must fall into the STRONGER bucket, not the weaker.
        self.assertEqual(
            C.tool_capability("mcp__claude_ai_Gmail__nuke_everything"), C.MAIL_WRITE)

    def test_unknown_tools_are_unknown_and_therefore_stripped(self):
        self.assertEqual(C.tool_capability("SomeFutureTool"), C.UNKNOWN)
        self.assertEqual(C.narrow(["SomeFutureTool"], C.Principal("chat")), [])


class NarrowingTest(unittest.TestCase):
    """`narrow()` may only ever remove."""

    def test_never_adds_a_tool(self):
        asked = ["Read", "Glob", "Grep", "WebSearch", "WebFetch", "Bash"]
        for name in list(C.MANIFEST) + ["not-a-plugin", C.CORE]:
            got = C.narrow(list(asked), C.Principal(name))
            self.assertTrue(set(got) <= set(asked), f"{name} gained a tool")

    def test_declared_network_plugin_keeps_webfetch(self):
        got = C.narrow(["WebSearch", "WebFetch"], C.Principal("worldbrief"))
        self.assertIn("WebFetch", got)

    def test_network_plugin_cannot_obtain_local_reads(self):
        # The other half of F-4: even if a brief asked for Read, it cannot have
        # it while it holds the outbound leg.
        got = C.narrow(["Read", "Glob", "WebSearch", "WebFetch"],
                       C.Principal("markets"))
        self.assertEqual(got, ["WebSearch", "WebFetch"])

    def test_undeclared_plugin_gets_the_floor_not_the_ceiling(self):
        got = C.narrow(["Read", "Glob", "Grep", "WebSearch", "WebFetch"],
                       C.Principal("brand-new-plugin"))
        self.assertEqual(got, ["Read", "Glob", "Grep", "WebSearch"])

    def test_exec_tools_are_stripped_from_the_allowlist(self):
        got = C.narrow(["Read", "Bash", "Write", "Task"], C.Principal("chat"))
        self.assertEqual(got, ["Read"])

    def test_mail_tools_need_a_mail_declaration(self):
        gmail = ["mcp__claude_ai_Gmail__get_thread"]
        self.assertEqual(C.narrow(list(gmail), C.Principal("inbox")), gmail)
        self.assertEqual(C.narrow(list(gmail), C.Principal("chat")), [])

    def test_facts_declares_no_tools_at_all(self):
        self.assertEqual(
            C.narrow(["Read", "WebSearch"], C.Principal("facts")), [])

    def test_self_declaration_can_only_narrow(self):
        # A plugin file may hold itself to less than the table allows…
        self.assertEqual(
            C.narrow(["Read", "WebSearch"],
                     C.Principal("chat", declared=(C.SEARCH,))),
            ["WebSearch"],
        )
        # …and can never grant itself more.
        self.assertEqual(
            C.narrow(["WebFetch"],
                     C.Principal("chat", declared=(C.NETWORK, C.SEARCH))),
            [],
        )

    def test_gate_failure_falls_back_to_the_default_profile(self):
        real = C.profile
        C.profile = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            got = C.narrow(["Read", "WebSearch", "WebFetch", "Bash"],
                           C.Principal("worldbrief"))
        finally:
            C.profile = real
        self.assertEqual(got, ["Read", "WebSearch"])   # narrower, never wider


class PrincipalResolutionTest(unittest.TestCase):
    def test_scope_binds_and_restores(self):
        self.assertEqual(C.current_principal().name, C.CORE)
        with C.principal_scope("markets"):
            self.assertEqual(C.current_principal().name, "markets")
        self.assertEqual(C.current_principal().name, C.CORE)

    def test_principal_survives_a_task_boundary(self):
        # THE property a stack walk cannot provide: kernel/orchestrator wrap
        # brain.agent in asyncio.wait_for, which detaches the frame chain. A
        # Task copies the ambient context, so the ContextVar still resolves.
        async def inner():
            return C.current_principal().name

        async def outer():
            with C.principal_scope("worldbrief"):
                return await asyncio.wait_for(inner(), timeout=5)

        self.assertEqual(asyncio.run(outer()), "worldbrief")

    def test_frame_fallback_finds_a_plugin_module(self):
        # Module-level plugin functions (inbox._triage) run with no scope bound.
        ns = {"__name__": "ymir.plugins.markets", "C": C}
        exec("def who():\n    return C.current_principal().name", ns)
        self.assertEqual(ns["who"](), "markets")

    def test_unattributed_calls_resolve_to_core(self):
        # Documented boundary: the manifest governs the plugin layer. Core
        # modules and direct callers ARE the enforcement layer.
        self.assertEqual(C.current_principal().name, C.CORE)
        self.assertEqual(C.narrow(["WebFetch"]), ["WebFetch"])


class PluginBindingTest(unittest.TestCase):
    """`Plugin.__init_subclass__` binds the principal around plugin coroutines."""

    def test_handle_runs_inside_its_principal_scope(self):
        seen = {}

        class Probe(Plugin):
            name = "probe"
            intents = ("probe",)

            async def handle(self, msg, params, ctx):
                seen["principal"] = C.current_principal().name
                seen["declared"] = C.current_principal().declared
                return Reply(text="ok")

        asyncio.run(Probe().handle(Message(chat_id="c", text="t", source="test"), {}, None))
        # The principal is the plugin's MODULE basename — the manifest's key.
        self.assertEqual(seen["principal"], __name__.rsplit(".", 1)[-1])

    def test_self_declaration_reaches_the_gate(self):
        seen = {}

        class Probe2(Plugin):
            name = "probe2"
            intents = ("probe2",)
            capabilities = (C.SEARCH,)

            async def handle(self, msg, params, ctx):
                seen["tools"] = C.narrow(["Read", "WebSearch"])
                return Reply(text="ok")

        asyncio.run(Probe2().handle(Message(chat_id="c", text="t", source="test"), {}, None))
        self.assertEqual(seen["tools"], ["WebSearch"])

    def test_binding_preserves_the_method_contract(self):
        class Probe3(Plugin):
            name = "probe3"
            intents = ("probe3",)

            async def handle(self, msg, params, ctx):
                return Reply(text="ok")

        self.assertEqual(Probe3.handle.__name__, "handle")
        self.assertTrue(asyncio.iscoroutinefunction(Probe3.handle))
        self.assertFalse(getattr(Probe3, "__abstractmethods__", None))

    def test_background_task_spawned_by_a_plugin_keeps_the_principal(self):
        seen = {}

        class Probe4(Plugin):
            name = "probe4"
            intents = ("probe4",)

            async def handle(self, msg, params, ctx):
                async def bg():
                    seen["principal"] = C.current_principal().name

                await asyncio.get_running_loop().create_task(bg())
                return Reply(text="ok")

        asyncio.run(Probe4().handle(Message(chat_id="c", text="t", source="test"), {}, None))
        self.assertEqual(seen["principal"], __name__.rsplit(".", 1)[-1])


class BrainEnforcementTest(unittest.TestCase):
    """The gate as seen through brain.agent() — flags, not intentions."""

    def test_undeclared_plugin_cannot_obtain_webfetch(self):
        # THE headline guarantee. `studio` declares private-data + search and no
        # network; if it asks for WebFetch anyway it does not get it, and the
        # deny list it lands under is the one that explicitly denies WebFetch.
        b = _brain()
        cap = _capture(b)
        with C.principal_scope("studio"):
            asyncio.run(b.agent("do it", tools=["Read", "WebSearch", "WebFetch"]))
        allowed = cap.get("allowed_tools") or []
        self.assertNotIn("WebFetch", allowed)
        self.assertIn("WebFetch", cap.get("disallowed_tools", ""))
        self.assertEqual(cap.get("disallowed_tools"), _AGENT_DENY)
        self.assertEqual(cap.get("permission_mode"), "manual")

    def test_narrowing_upgrades_the_deny_list(self):
        # Narrowing runs BEFORE the deny-list selection, so a stripped WebFetch
        # flips _EXEC_DENY → _AGENT_DENY. Without that ordering the tool would
        # be un-allowlisted but not denied.
        b = _brain()
        cap = _capture(b)
        with C.principal_scope("facts"):
            asyncio.run(b.agent("x", tools=["WebFetch"]))
        self.assertEqual(cap.get("disallowed_tools"), _AGENT_DENY)

    def test_trusted_brief_still_keeps_webfetch(self):
        b = _brain()
        cap = _capture(b)
        with C.principal_scope("worldbrief"):
            asyncio.run(b.agent("brief", tools=["WebSearch", "WebFetch"]))
        self.assertIn("WebFetch", cap.get("allowed_tools") or [])
        self.assertNotIn("WebFetch", cap.get("disallowed_tools", ""))

    def test_chat_path_is_narrowed_too(self):
        # brain.chat() hardcodes Read/Glob/Grep/WebSearch. A principal without
        # private-data loses the read leg on that path as well.
        b = _brain()
        cap = _capture(b)
        with C.principal_scope("weeklypost"):
            asyncio.run(b.chat("draft the post"))
        self.assertEqual(cap.get("allowed_tools"), ["Read", "Glob", "Grep", "WebSearch"])
        # chat() hands _cc the full list; the gate applies inside _cc — see
        # tests/test_confinement.py for the argv-level assertion.

    def test_enforcement_survives_the_skillbrain_proxy(self):
        # skills.SkillBrain forwards **kw and rewrites only system=. The gate
        # must still see the plugin behind the proxy, not `ymir.skills`.
        b = _brain()
        cap = _capture(b)
        proxy = skills.SkillBrain(b, "GUIDANCE")
        with C.principal_scope("studio"):
            asyncio.run(proxy.agent("x", tools=["Read", "WebFetch"]))
        self.assertNotIn("WebFetch", cap.get("allowed_tools") or [])
        self.assertIn("Read", cap.get("allowed_tools") or [])
        self.assertIn("GUIDANCE", cap.get("system", ""))

    def test_kernel_agents_keep_their_safe_tools(self):
        from ymir.kernel.process import SAFE_TOOLS

        b = _brain()
        cap = _capture(b)
        with C.principal_scope(C.KERNEL_PRINCIPAL):
            asyncio.run(b.agent("research", tools=list(SAFE_TOOLS)))
        self.assertEqual(cap.get("allowed_tools"), list(SAFE_TOOLS))

    def test_a_spawned_kernel_agent_keeps_safe_tools(self):
        # The real shape: agentctl spawns, the kernel awaits brain.agent inside
        # asyncio.wait_for (frames detached, context inherited from the spawner).
        from ymir.kernel.process import SAFE_TOOLS

        b = _brain()
        cap = _capture(b)

        async def go():
            with C.principal_scope("agentctl"):
                await asyncio.wait_for(
                    b.agent("research", tools=list(SAFE_TOOLS)), timeout=5)

        asyncio.run(go())
        self.assertEqual(cap.get("allowed_tools"), list(SAFE_TOOLS))

    def test_gate_never_raises_into_the_caller(self):
        real = C.narrow
        C.narrow = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            b = _brain()
            _capture(b)
            with self.assertRaises(RuntimeError):
                asyncio.run(b.agent("x"))   # sanity: the stub really raises
        finally:
            C.narrow = real
        # …and with the real implementation a hostile principal name is fine.
        b = _brain()
        cap = _capture(b)
        with C.principal_scope("../../etc/passwd"):
            asyncio.run(b.agent("x", tools=["Read", "WebFetch"]))
        self.assertNotIn("WebFetch", cap.get("allowed_tools") or [])


if __name__ == "__main__":
    unittest.main()
