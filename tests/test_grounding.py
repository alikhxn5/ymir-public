"""Tests for the grounding / source-credibility layer (roadmap Pillar 5).

Deterministic, no network: scriptable fakes drive every path.

Post-adversarial-review spec:
  * verify + grounding are ONE combined tool-free judge call per result
    (judge_result) — not two back-to-back ~60-90s round-trips.
  * the judge runs ONLY via brain.judge (tool-free). No brain.chat fallback:
    judged text embeds untrusted web content, and chat holds WebFetch. A brain
    without judge SKIPS the audit (fail-open), never downgrades to chat.
  * a revision is accepted only when the ORIGINAL fit the audit window (no
    silent tail loss), is a string, and didn't balloon (injection guard).
  * malformed auditor JSON shapes (int/str issues, dict revised) can never
    raise — a finished agent result must never be discarded by its audit.
  * the orchestrator skips the ground-only audit for short answers (nothing
    to audit -> no quota spent).

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_grounding -v
"""

from __future__ import annotations

import asyncio
import json
import unittest

from ymir.events import Message, Reply
from ymir.kernel.grounding import (
    _AUDIT_WINDOW,
    _GROUND_SYSTEM,
    _VERIFY_RULES,
    STATUS_DISABLED,
    STATUS_PASSED,
    STATUS_REVISED,
    STATUS_REVISION_REJECTED,
    STATUS_SKIPPED,
    STATUS_UNAUDITED,
    STATUS_UNAVAILABLE,
    STATUS_VERIFY_FAILED,
    ground_result,
    judge_result,
    qualification,
    worst,
)
from ymir.kernel.process import Kernel, SOURCE_QUALITY, _AGENT_SYSTEM
from ymir.kernel import verify as verify_mod
from ymir.kernel.orchestrator import _GROUND_MIN, Orchestrator
from ymir.plugins.agentctl import AgentCtlPlugin
from ymir.plugins.orchestrate import OrchestratePlugin

_GLOG = "ymir.kernel.grounding"

REVISED = "Rates likely fall in Q4 [MED] (Reuters). I couldn't find an authoritative source for the ETH claim."
AUDIT_FLAGGED = (
    '{"ok": true, "gap": "", "grounded": false,'
    ' "issues": ["ETH price claim cites only a blog"],'
    f' "revised": "{REVISED}"}}'
)
AUDIT_CLEAN = '{"ok": true, "gap": "", "grounded": true, "issues": [], "revised": ""}'

# Long enough that the orchestrator's short-answer skip does NOT apply.
LONG_RESULT = (
    "Rates fall in Q4 per three separate desks. ETH hits 10k according to"
    " someblog.io. The Fed minutes hint at two cuts, per Reuters coverage of"
    " the March meeting, while futures markets price a 70% chance of easing"
    " by November. Housing starts are flat month-over-month."
)


class AuditBrain:
    """judge() is the tool-free judged path; chat() exists only for the
    orchestrator's plan/synthesis calls and must NEVER carry an audit."""

    # The orchestrate plugin gates on this before it builds an Orchestrator.
    cc = True

    def __init__(self, audit_reply=AUDIT_FLAGGED, audit_raises=False,
                 audit_exc=None):
        self.audit_reply = audit_reply
        self.audit_raises = audit_raises or audit_exc is not None
        # The exact exception the judge raises. grounding imposes no deadline
        # of its own (no asyncio import); the 120s cap lives in Brain.judge, so
        # a judge timeout reaches grounding as an ordinary raised exception and
        # has to be provable that way.
        self.audit_exc = audit_exc
        self.audit_calls = 0
        self.chat_calls = 0

    async def agent(self, prompt, system="", tools=None, chat_id=None):
        return LONG_RESULT

    async def judge(self, prompt, system="", max_tokens=1000, chat_id=None):
        self.audit_calls += 1
        if self.audit_raises:
            raise self.audit_exc or RuntimeError("auditor down")
        return self.audit_reply

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        self.chat_calls += 1
        if "research lead deciding" in system:
            return '{"fan_out": false, "subtasks": []}'
        return "{}"


class ChatOnlyBrain:
    """A brain with NO judge — audits must be skipped, chat never called."""

    def __init__(self):
        self.chat_calls = 0

    async def chat(self, prompt, system="", max_tokens=1000, history=None, chat_id=None):
        self.chat_calls += 1
        return AUDIT_FLAGGED


class GroundResultTest(unittest.TestCase):
    def test_flagged_result_is_revised_with_issues(self):
        brain = AuditBrain()
        text, issues = asyncio.run(ground_result(brain, "forecast rates", "Rates fall. ETH 10k."))
        self.assertEqual(text, REVISED)
        self.assertEqual(issues, ["ETH price claim cites only a blog"])

    def test_clean_result_is_returned_untouched(self):
        brain = AuditBrain(audit_reply=AUDIT_CLEAN)
        text, issues = asyncio.run(ground_result(brain, "g", "All good [HIGH] (Fed.gov)."))
        self.assertEqual(text, "All good [HIGH] (Fed.gov).")
        self.assertEqual(issues, [])

    def test_fail_open_on_auditor_error(self):
        brain = AuditBrain(audit_raises=True)
        text, issues = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual((text, issues), ("original", []))

    def test_fail_open_on_garbage_output(self):
        brain = AuditBrain(audit_reply="not json at all")
        text, issues = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual((text, issues), ("original", []))

    def test_flagged_but_empty_revision_keeps_original(self):
        brain = AuditBrain(audit_reply='{"grounded": false, "issues": ["x"], "revised": ""}')
        text, _ = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual(text, "original")

    def test_empty_result_is_not_audited(self):
        brain = AuditBrain()
        asyncio.run(ground_result(brain, "g", "   "))
        self.assertEqual(brain.audit_calls, 0)

    # ---- adversarial-review regressions ----

    def test_no_judge_brain_skips_audit_never_falls_back_to_chat(self):
        brain = ChatOnlyBrain()
        text, issues = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual((text, issues), ("original", []))
        self.assertEqual(brain.chat_calls, 0,
                         "audit must SKIP, not downgrade to tool-bearing chat")

    def test_long_report_never_loses_its_tail(self):
        # original longer than the audit window -> revision must be refused
        long_text = "claim. " * 1200  # ~8400 chars > _AUDIT_WINDOW
        self.assertGreater(len(long_text), _AUDIT_WINDOW)
        brain = AuditBrain()
        text, issues = asyncio.run(ground_result(brain, "g", long_text))
        self.assertEqual(text, long_text.strip())
        self.assertTrue(issues, "issues are still reported even when revision is refused")

    def test_ballooned_revision_is_refused(self):
        huge = '{"grounded": false, "issues": ["x"], "revised": "' + "A" * 9000 + '"}'
        brain = AuditBrain(audit_reply=huge)
        text, _ = asyncio.run(ground_result(brain, "g", "tiny claim."))
        self.assertEqual(text, "tiny claim.")

    def test_int_issues_never_raises(self):
        brain = AuditBrain(audit_reply='{"grounded": false, "issues": 3, "revised": "ok text"}')
        text, issues = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual(issues, [])

    def test_string_issues_not_char_split(self):
        brain = AuditBrain(
            audit_reply='{"grounded": false, "issues": "ETH claim weak", "revised": ""}'
        )
        _, issues = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual(issues, ["ETH claim weak"])

    def test_dict_revised_is_ignored(self):
        brain = AuditBrain(
            audit_reply='{"grounded": false, "issues": ["x"], "revised": {"a": 1}}'
        )
        text, _ = asyncio.run(ground_result(brain, "g", "original"))
        self.assertEqual(text, "original")


class JudgeResultTest(unittest.TestCase):
    def test_combined_verdict_carries_verify_and_ground(self):
        brain = AuditBrain(
            audit_reply='{"ok": false, "gap": "no coverage of X",'
                        ' "grounded": false, "issues": ["y"], "revised": "better [LOW]"}'
        )
        v = asyncio.run(judge_result(brain, "g", "some longer claim text"))
        self.assertFalse(v.ok)
        self.assertEqual(v.gap, "no coverage of X")
        self.assertEqual(v.text, "better [LOW]")
        self.assertEqual(v.issues, ["y"])
        self.assertEqual(brain.audit_calls, 1, "verify+ground must be ONE call")

    def test_ground_flag_off_never_revises(self):
        brain = AuditBrain()
        v = asyncio.run(judge_result(brain, "g", "original", ground=False))
        self.assertEqual(v.text, "original")

    def test_non_string_gap_is_dropped(self):
        brain = AuditBrain(audit_reply='{"ok": false, "gap": {"weird": 1}}')
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.gap, "")


class KernelGroundingTest(unittest.TestCase):
    def _notify(self):
        sent = []

        async def notify(chat_id, reply: Reply):
            sent.append((chat_id, reply.text))

        return notify, sent

    def _run_agent(self, brain, **kw):
        notify, sent = self._notify()

        async def go():
            k = Kernel(brain, notify, default_owner="u", **kw)
            proc = k.spawn("forecast rates")
            await proc._task
            return proc

        return asyncio.run(go()), sent

    def test_report_carries_trust_tagged_revision_in_one_judge_call(self):
        brain = AuditBrain()
        proc, sent = self._run_agent(brain)
        self.assertEqual(proc.state, "done")
        self.assertEqual(proc.result, REVISED)
        self.assertTrue(any("[MED]" in t for _, t in sent),
                        "user report must carry the trust-tagged revision")
        self.assertTrue(any("grounding" in m["msg"] for m in proc.logs()),
                        "grounding issues must land in the agent log")
        self.assertEqual(brain.audit_calls, 1,
                         "happy path = exactly ONE judge round-trip (merged)")

    def test_judge_failure_never_blocks_a_result(self):
        brain = AuditBrain(audit_raises=True)
        proc, sent = self._run_agent(brain)
        self.assertEqual(proc.state, "done")
        self.assertIn("ETH", proc.result)   # original, un-revised
        self.assertTrue(sent)

    def test_ground_flag_off_keeps_original_text(self):
        brain = AuditBrain()
        proc, _ = self._run_agent(brain, ground_results=False)
        self.assertIn("ETH", proc.result,
                      "with grounding off, the judge's revision must not apply")

    def test_both_flags_off_means_zero_judge_calls(self):
        brain = AuditBrain()
        proc, _ = self._run_agent(brain, self_verify=False, ground_results=False)
        self.assertEqual(brain.audit_calls, 0)
        self.assertIn("ETH", proc.result)


class OrchestratorGroundingTest(unittest.TestCase):
    def test_single_mode_answer_is_grounded(self):
        brain = AuditBrain()

        async def go():
            return await Orchestrator(brain).run("forecast rates")

        out = asyncio.run(go())
        self.assertEqual(out["answer"], REVISED)

    def test_short_single_answer_skips_the_audit(self):
        brain = AuditBrain()

        async def agent(prompt, system="", tools=None, chat_id=None):
            return "done."

        brain.agent = agent

        async def go():
            return await Orchestrator(brain).run("tiny task")

        out = asyncio.run(go())
        self.assertEqual(out["answer"], "done.")
        self.assertEqual(brain.audit_calls, 0,
                         "short ground-only audits are skipped (quota)")
        self.assertLess(len("done."), _GROUND_MIN)


class JudgeIsolationTest(unittest.TestCase):
    """The judges evaluate text derived from UNTRUSTED web content, so they
    must run tool-FREE — never through chat (which holds WebFetch)."""

    def test_brain_judge_is_tool_free(self):
        from ymir.brain import Brain
        from ymir.config import Config

        b = Brain(Config())
        captured: dict = {}

        async def fake_cc(prompt, **kw):
            captured.update(kw)
            return '{"ok": true}'

        b._cc = fake_cc  # type: ignore[method-assign]
        asyncio.run(b.judge("judge this", system="s"))
        self.assertEqual(captured.get("permission_mode"), "manual")
        self.assertFalse(captured.get("allowed_tools"),
                         "judge must not allowlist ANY tool")
        deny = captured.get("disallowed_tools", "")
        for tool in ("Bash", "Write", "Edit", "WebFetch", "WebSearch", "Task"):
            self.assertIn(tool, deny, f"{tool} must be denied for the judge")

    def test_verify_and_grounding_use_judge_never_chat(self):
        brain = AuditBrain(audit_reply='{"ok": true, "gap": ""}')

        async def go():
            await ground_result(brain, "g", "some result text")
            await verify_mod.verify_result(brain, "g", "some result text")

        asyncio.run(go())
        self.assertEqual(brain.audit_calls, 2)
        self.assertEqual(brain.chat_calls, 0)

    def test_verify_without_judge_accepts_and_never_chats(self):
        brain = ChatOnlyBrain()
        ok, gap = asyncio.run(verify_mod.verify_result(brain, "g", "result"))
        self.assertEqual((ok, gap), (True, ""))
        self.assertEqual(brain.chat_calls, 0)


class VerdictStatusTest(unittest.TestCase):
    """Every failure branch used to return a Verdict BYTE-IDENTICAL to a clean
    pass, so no reporting layer could tell "checked and fine" from "never
    actually checked". `status` is that missing distinction, and these tests
    pin one status per real outcome."""

    def test_clean_pass_is_passed(self):
        brain = AuditBrain(audit_reply=AUDIT_CLEAN)
        v = asyncio.run(judge_result(brain, "g", "All good [HIGH] (Fed.gov)."))
        self.assertEqual(v.status, STATUS_PASSED)
        self.assertEqual(qualification(v.status), "",
                         "a clean pass says nothing extra to the user")

    def test_a_failed_verify_half_is_never_reported_as_passed(self):
        """The judge said in as many words that the report does not achieve the
        goal. The first cut of this field stamped PASSED as soon as the JSON
        parsed and only the GROUNDING branches ever downgraded it, so `ok: false`
        shipped labelled "passed" — the exact dishonesty the field exists to end.
        """
        brain = AuditBrain(audit_reply=json.dumps(
            {"ok": False, "gap": "never answers the second half",
             "grounded": True, "issues": [], "revised": ""}))
        v = asyncio.run(judge_result(brain, "g", "A partial answer."))
        self.assertEqual(v.status, STATUS_VERIFY_FAILED)
        self.assertFalse(v.ok)
        self.assertEqual(v.text, "A partial answer.", "the result is never lost")
        self.assertIn("partial", qualification(v.status).lower(),
                      "the reader has to be told it does not fully answer them")

    def test_a_failed_verify_half_survives_an_accepted_rewrite(self):
        """Rewriting a claim's sourcing does not make the answer complete, so an
        accepted revision must not overwrite the verify half's verdict."""
        brain = AuditBrain(audit_reply=json.dumps(
            {"ok": False, "gap": "half the question is untouched",
             "grounded": False, "issues": ["ETH 10k unsourced"],
             "revised": REVISED}))
        v = asyncio.run(judge_result(brain, "g", "Rates fall. ETH 10k."))
        self.assertEqual(v.text, REVISED, "the rewrite is still taken")
        self.assertEqual(v.status, STATUS_VERIFY_FAILED,
                         "worst() keeps the louder of the two halves")

    def test_accepted_revision_is_revised(self):
        brain = AuditBrain()
        v = asyncio.run(judge_result(brain, "g", "Rates fall. ETH 10k."))
        self.assertEqual(v.status, STATUS_REVISED)
        self.assertEqual(v.text, REVISED)

    def test_revision_rejected_for_an_oversized_original(self):
        """The report was flagged, the rewrite was refused to protect the tail,
        and the user is shown the UNREVISED original. This is the state most
        likely to reach him looking clean."""
        long_text = "claim. " * 1200
        self.assertGreater(len(long_text), _AUDIT_WINDOW)
        brain = AuditBrain()
        v = asyncio.run(judge_result(brain, "g", long_text))
        self.assertEqual(v.status, STATUS_REVISION_REJECTED)
        self.assertEqual(v.text, long_text.strip(), "the result is never lost")
        self.assertTrue(v.issues)

    def test_revision_rejected_for_a_ballooned_revision(self):
        huge = '{"grounded": false, "issues": ["x"], "revised": "' + "A" * 9000 + '"}'
        brain = AuditBrain(audit_reply=huge)
        v = asyncio.run(judge_result(brain, "g", "tiny claim."))
        self.assertEqual(v.status, STATUS_REVISION_REJECTED)
        self.assertEqual(v.text, "tiny claim.")

    def test_flagged_with_no_rewrite_offered_is_revision_rejected(self):
        brain = AuditBrain(audit_reply='{"grounded": false, "issues": ["x"], "revised": ""}')
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_REVISION_REJECTED)

    def test_judge_exception_is_unavailable(self):
        brain = AuditBrain(audit_raises=True)
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(v.text, "original")

    def test_judge_timeout_is_unavailable(self):
        brain = AuditBrain(audit_exc=asyncio.TimeoutError("judge timed out"))
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(v.text, "original")

    def test_missing_judge_is_unavailable(self):
        brain = ChatOnlyBrain()
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(brain.chat_calls, 0)

    def test_prose_reply_with_no_json_is_unavailable_and_logged(self):
        """The likeliest real failure and, until now, the quietest one."""
        brain = AuditBrain(audit_reply="Looks fine to me, no notes.")
        with self.assertLogs(_GLOG, level="WARNING") as cm:
            v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(v.text, "original")
        self.assertTrue(cm.output, "a silently unverified result must say so")

    def test_unparseable_json_is_unavailable(self):
        brain = AuditBrain(audit_reply='{"ok": true, "gap": "unterminated}')
        v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(v.text, "original")

    def test_non_dict_json_is_unavailable(self):
        """Defensive branch. The brace-anchored regex means a parsed non-object
        cannot arrive from a real judge today, so this is driven white-box
        rather than pretending a judge reply can produce it. It stays covered
        because that regex is the only thing between here and a silent pass."""
        from unittest import mock

        from ymir.kernel import grounding as g

        brain = AuditBrain(audit_reply=AUDIT_CLEAN)
        with mock.patch.object(g.json, "loads", return_value=[1, 2, 3]):
            v = asyncio.run(judge_result(brain, "g", "original"))
        self.assertEqual(v.status, STATUS_UNAVAILABLE)
        self.assertEqual(v.text, "original")

    def test_empty_input_is_skipped(self):
        brain = AuditBrain()
        v = asyncio.run(judge_result(brain, "g", "   "))
        self.assertEqual(v.status, STATUS_SKIPPED)
        self.assertEqual(brain.audit_calls, 0)

    def test_both_switches_off_is_disabled_and_never_warns(self):
        """Intentionally off is not a fault. A warning here would train the
        owner to ignore the warnings that do matter."""
        brain = AuditBrain()
        with self.assertNoLogs(_GLOG, level="WARNING"):
            v = asyncio.run(judge_result(brain, "g", "original",
                                         verify=False, ground=False))
        self.assertEqual(v.status, STATUS_DISABLED)
        self.assertEqual(v.text, "original")
        self.assertEqual(brain.audit_calls, 0)
        self.assertEqual(qualification(v.status), "")

    def test_worst_keeps_the_least_verified_of_two_passes(self):
        self.assertEqual(worst(STATUS_PASSED, STATUS_UNAVAILABLE), STATUS_UNAVAILABLE)
        self.assertEqual(worst(STATUS_UNAVAILABLE, STATUS_PASSED), STATUS_UNAVAILABLE)
        self.assertEqual(worst(STATUS_PASSED, STATUS_REVISED), STATUS_REVISED)
        self.assertEqual(worst(STATUS_DISABLED, STATUS_PASSED), STATUS_PASSED)
        self.assertEqual(worst(STATUS_PASSED, STATUS_REVISION_REJECTED),
                         STATUS_REVISION_REJECTED)


class StatusVocabularyTest(unittest.TestCase):
    """The status set is closed on purpose. A seventh state that nobody ranked
    and nobody wrote a caveat for would silently sort as "fine"."""

    def test_every_status_has_a_rank(self):
        from ymir.kernel import grounding as g
        self.assertEqual(set(g._RANK), set(g.STATUSES))

    def test_every_loud_status_has_a_caveat_and_every_quiet_one_has_none(self):
        from ymir.kernel import grounding as g
        loud = {g.STATUS_UNAVAILABLE, g.STATUS_UNAUDITED,
                g.STATUS_VERIFY_FAILED, g.STATUS_REVISION_REJECTED}
        for s in g.STATUSES:
            with self.subTest(status=s):
                if s in loud:
                    self.assertTrue(qualification(s), f"{s} must speak")
                else:
                    self.assertEqual(qualification(s), "", f"{s} must stay quiet")

    def test_unaudited_is_loud_and_skipped_is_quiet(self):
        """These two used to be the same value. `skipped` is the quiet state for
        text not worth auditing (a two-line answer). `unaudited` is text the user
        WILL read that no judge ever saw — a fallback answer, an un-rejudged
        retry. Collapsing them hid the second behind the first."""
        self.assertEqual(qualification(STATUS_SKIPPED), "")
        self.assertTrue(qualification(STATUS_UNAUDITED))
        self.assertEqual(worst(STATUS_SKIPPED, STATUS_UNAUDITED),
                         STATUS_UNAUDITED)


class QualificationTest(unittest.TestCase):
    """The one line the user actually sees when a check did not happen."""

    def test_unavailable_gets_one_short_plain_line(self):
        q = qualification(STATUS_UNAVAILABLE)
        self.assertTrue(q)
        self.assertEqual(len(q.splitlines()), 1, "phone-sized: one line")
        self.assertLessEqual(len(q), 140)

    def test_revision_rejected_gets_its_own_line(self):
        q = qualification(STATUS_REVISION_REJECTED)
        self.assertTrue(q)
        self.assertEqual(len(q.splitlines()), 1)
        self.assertLessEqual(len(q), 140)

    def test_quiet_states_say_nothing(self):
        for st in (STATUS_PASSED, STATUS_REVISED, STATUS_SKIPPED,
                   STATUS_DISABLED, "", "nonsense"):
            self.assertEqual(qualification(st), "", st)

    def test_no_invented_trust_tags_in_the_everyday_voice(self):
        """brain.py keeps [HIGH]/[MED]/[LOW] an agent-side convention that is
        banned from the chat voice; the qualification must not smuggle one in."""
        for st in (STATUS_UNAVAILABLE, STATUS_REVISION_REJECTED):
            for tag in ("[HIGH]", "[MED]", "[LOW]"):
                self.assertNotIn(tag, qualification(st))


class FakeMemory:
    """Captures what _persist would make durable in memory.db."""

    def __init__(self):
        self.rows = []

    def add(self, chat_id, role, content, source="", meta=None):
        self.rows.append({"chat_id": chat_id, "role": role, "content": content,
                          "source": source, "meta": meta or {}})


class KernelVerificationStatusTest(unittest.TestCase):
    """The kernel is where a failed audit turns into a delivered report and a
    durable memory row, so the status has to survive both."""

    def _run_agent(self, brain, memory=None, **kw):
        sent = []

        async def notify(chat_id, reply: Reply):
            sent.append((chat_id, reply.text))

        async def go():
            k = Kernel(brain, notify, default_owner="u", memory=memory,
                       checkpoint_store=False, **kw)
            proc = k.spawn("forecast rates")
            await proc._task
            return proc

        return asyncio.run(go()), sent

    def test_unavailable_judge_qualifies_the_report_without_losing_it(self):
        brain = AuditBrain(audit_raises=True)
        proc, sent = self._run_agent(brain)
        self.assertEqual(proc.state, "done")
        self.assertEqual(proc.verification, STATUS_UNAVAILABLE)
        self.assertIn("ETH", proc.result, "fail-open: the result is delivered whole")
        report = "\n".join(t for _, t in sent)
        self.assertIn("ETH", report)
        self.assertIn(qualification(STATUS_UNAVAILABLE), report)
        self.assertEqual(brain.audit_calls, 1, "no extra judge call was bought")

    def test_clean_pass_adds_no_qualification(self):
        brain = AuditBrain(audit_reply=AUDIT_CLEAN)
        proc, sent = self._run_agent(brain)
        self.assertEqual(proc.verification, STATUS_PASSED)
        report = "\n".join(t for _, t in sent)
        self.assertNotIn(qualification(STATUS_UNAVAILABLE), report)
        self.assertNotIn(qualification(STATUS_REVISION_REJECTED), report)

    def test_accepted_revision_is_recorded_as_revised(self):
        brain = AuditBrain()
        proc, _ = self._run_agent(brain)
        self.assertEqual(proc.verification, STATUS_REVISED)
        self.assertEqual(proc.result, REVISED)

    def test_switched_off_is_disabled_and_silent(self):
        brain = AuditBrain()
        with self.assertNoLogs(_GLOG, level="WARNING"):
            proc, sent = self._run_agent(brain, self_verify=False,
                                         ground_results=False)
        self.assertEqual(proc.verification, STATUS_DISABLED)
        self.assertEqual(brain.audit_calls, 0)
        report = "\n".join(t for _, t in sent)
        self.assertNotIn(qualification(STATUS_UNAVAILABLE), report)

    def test_unverified_result_carries_its_caveat_into_durable_memory(self):
        """memory.db rows are re-read as context later, so an unchecked result
        that lands there unqualified is how "never checked" becomes remembered
        fact."""
        mem = FakeMemory()
        brain = AuditBrain(audit_raises=True)
        proc, _ = self._run_agent(brain, memory=mem)
        self.assertTrue(mem.rows)
        row = mem.rows[-1]
        self.assertIn("ETH", row["content"])
        self.assertIn(qualification(STATUS_UNAVAILABLE), row["content"])
        self.assertEqual(row["meta"].get("verification"), STATUS_UNAVAILABLE)
        self.assertEqual(proc.verification, STATUS_UNAVAILABLE)

    def test_status_is_exposed_on_the_api_view(self):
        brain = AuditBrain(audit_raises=True)
        proc, _ = self._run_agent(brain)
        self.assertEqual(proc.as_dict().get("verification"), STATUS_UNAVAILABLE)


class AgentCtlQualificationTest(unittest.TestCase):
    """agentctl's inspect view truncates the RESULT at 600 chars. The caveat
    must be attached AFTER that cut, or the one line that matters is the one
    that falls off."""

    def _ctx(self, kernel):
        class Ctx:
            pass

        c = Ctx()
        c.kernel = kernel
        return c

    def test_qualification_survives_the_600_char_result_truncation(self):
        long_result = "Rates fall in Q4 per three desks. " * 40  # > 600 chars
        self.assertGreater(len(long_result), 600)

        sent = []

        async def notify(chat_id, reply: Reply):
            sent.append(reply.text)

        async def go():
            brain = AuditBrain(audit_raises=True)

            async def agent(prompt, system="", tools=None, chat_id=None):
                return long_result

            brain.agent = agent
            k = Kernel(brain, notify, default_owner="u", checkpoint_store=False)
            proc = k.spawn("forecast rates")
            await proc._task
            p = AgentCtlPlugin()
            reply = await p.handle(
                Message(chat_id="u", text=f"agent {proc.id}", source="imessage"),
                {"intent": "agentlog"}, self._ctx(k))
            return proc, reply.text

        proc, text = asyncio.run(go())
        self.assertEqual(proc.verification, STATUS_UNAVAILABLE)
        self.assertIn("truncated", text, "the result really is cut here")
        self.assertIn(qualification(STATUS_UNAVAILABLE), text)


class OrchestratorVerificationStatusTest(unittest.TestCase):
    def test_run_reports_the_audit_state_it_reached(self):
        brain = AuditBrain(audit_raises=True)

        async def go():
            return await Orchestrator(brain).run("forecast rates")

        out = asyncio.run(go())
        self.assertEqual(out["verification"], STATUS_UNAVAILABLE)
        self.assertIn("ETH", out["answer"], "the answer is never discarded")

    def test_clean_run_reports_the_state_too(self):
        brain = AuditBrain(audit_reply=AUDIT_CLEAN)

        async def go():
            return await Orchestrator(brain).run("forecast rates")

        out = asyncio.run(go())
        self.assertEqual(out["verification"], STATUS_PASSED)

    def test_short_answer_skip_is_reported_as_skipped_not_as_a_pass(self):
        brain = AuditBrain()

        async def agent(prompt, system="", tools=None, chat_id=None):
            return "done."

        brain.agent = agent

        async def go():
            return await Orchestrator(brain).run("tiny task")

        out = asyncio.run(go())
        self.assertEqual(out["verification"], STATUS_SKIPPED)
        self.assertEqual(brain.audit_calls, 0)


class OrchestratePluginQualificationTest(unittest.TestCase):
    def _ctx(self, brain):
        class Ctx:
            pass

        c = Ctx()
        c.brain = brain
        c.memory = None          # no clarify hook, so the run never waits

        async def notify(chat_id, reply: Reply):
            return None

        c.notify = notify
        return c

    def test_footer_carries_the_caveat_when_the_audit_never_ran(self):
        brain = AuditBrain(audit_raises=True)

        async def go():
            return await OrchestratePlugin().handle(
                Message(chat_id="u", text="deep dive on budget EVs in 2026",
                        source="imessage"),
                {"intent": "deepdive"}, self._ctx(brain))

        reply = asyncio.run(go())
        self.assertIn("ETH", reply.text)
        self.assertIn(qualification(STATUS_UNAVAILABLE), reply.text)

    def test_clean_run_gets_no_footer_caveat(self):
        brain = AuditBrain(audit_reply=AUDIT_CLEAN)

        async def go():
            return await OrchestratePlugin().handle(
                Message(chat_id="u", text="deep dive on budget EVs in 2026",
                        source="imessage"),
                {"intent": "deepdive"}, self._ctx(brain))

        reply = asyncio.run(go())
        self.assertNotIn(qualification(STATUS_UNAVAILABLE), reply.text)


class PromptDisciplineTest(unittest.TestCase):
    """Guard the Pillar-5 prompt invariants like test_tool_lock guards the deny list."""

    def test_agents_are_told_to_trust_tag(self):
        for tag in ("[HIGH]", "[MED]", "[LOW]"):
            self.assertIn(tag, SOURCE_QUALITY)

    def test_agents_are_told_grounded_refusal_beats_guessing(self):
        self.assertIn("couldn't find an authoritative source",
                      SOURCE_QUALITY.lower().replace("’", "'"))

    def test_agents_have_a_retrieval_depth_cap(self):
        self.assertIn("retrieval", _AGENT_SYSTEM.lower())

    def test_verifier_accepts_grounded_refusal(self):
        self.assertIn("refusal", verify_mod._VERIFY_PROMPT_RULES.lower())

    def test_the_live_verify_rules_accept_a_grounded_refusal(self):
        """The same invariant, asserted against the rules that actually SHIP.
        kernel/verify.py has no non-test importer left, so the guard above is
        the only thing keeping it alive; this one guards grounding's own
        _VERIFY_RULES, which is the text a real run sends."""
        self.assertIn("refusal", _VERIFY_RULES.lower())

    def test_judge_never_invents_facts(self):
        low = _GROUND_SYSTEM.lower()
        self.assertIn("never add", low)
        self.assertIn("auditor", low)

    def test_everyday_chat_keeps_honesty_without_bracket_tags(self):
        """The chat VOICE is a normal person (owner's ask, 2026-07-28): no
        bracket-tag jargon in replies. The honesty contract survives — the
        persona must still demand plain-words confidence and grounded
        refusal over guessing. Trust tags remain an agent-side convention
        (SOURCE_QUALITY above), which is where the grounding judge reads
        them."""
        from ymir import brain as brain_mod
        base = brain_mod._CHAT_BASE.lower().replace("’", "'")
        # tags are named only to BAN them from the voice
        self.assertIn("no bracket", base)
        # grounded refusal survives the humanization
        self.assertIn("authoritative", base)
        self.assertIn("instead of guessing", base)
        self.assertIn("not sure", base)


if __name__ == "__main__":
    unittest.main()
