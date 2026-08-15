"""grounding — merged verify + source-credibility judge (roadmap Pillars 1+5).

Research basis: citation ≠ correctness — labs run a *separate* CitationAgent
because generator agents "consistently chose SEO content over authoritative
sources", and fact-check accuracy DROPS as retrieval depth grows. This module
is that separate pass for Ymir, merged with the Pillar-1 self-verification
gate into ONE cheap, tool-free judge call per result (each call is a ~60-90s
`claude -p` on the user's Max quota — two back-to-back judges over the same
text was pure waste).

The judge: (a) verifies the result completely achieves the goal, (b) audits
whether each load-bearing claim is supported by an authoritative cited source,
tags claims [HIGH]/[MED]/[LOW], and rewrites unsupported claims into explicit
grounded refusals. It never adds facts of its own.

Hard rules (adversarial-review hardened):
  * runs ONLY via brain.judge (tool-free). NO brain.chat fallback — judged
    text embeds untrusted web content, and chat still holds native Read over
    $HOME plus WebSearch. Keeping the judge tool-free is the invariant; do not
    "restore" a chat fallback on the grounds that chat now denies WebFetch.
    A brain without judge skips the audit entirely.
  * fail-open end to end: no auditor output shape may ever raise, and a
    finished result is never lost — worst case it passes through unrevised.
  * fail-open is not the same as fail-silent. Every verdict carries a
    ``status`` naming what actually happened to the check, because a result
    that ships unaudited and a result that passed the audit used to be
    indistinguishable to everything downstream.
  * a revision is accepted only when the ORIGINAL fit the audit window (no
    silent tail loss) and did not balloon (injection guard).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .. import log

_log = log.get("kernel.grounding")

# Only this much of a report is shown to the judge; a revision is accepted
# only when the whole report fit (else the tail would silently vanish).
_AUDIT_WINDOW = 5000

_GROUND_SYSTEM = (
    "You are a strict verifier AND citation auditor for a research report."
    " You judge whether the report achieves its goal, and whether each"
    " load-bearing claim is genuinely supported by the source it cites — an"
    " authoritative source, not SEO spam, a random blog, or a forum. You"
    " NEVER ADD facts, sources, or conclusions of your own: you only grade,"
    " tag, soften, or flag what is already in the report. You output ONLY a"
    " JSON object, nothing else."
)

_VERIFY_KEYS = (
    '"ok": true|false, "gap": "<if not ok, the ONE specific missing piece or'
    ' unsupported claim to fix; else empty>"'
)
_GROUND_KEYS = (
    '"grounded": true|false, "issues": ["<each unsupported or weakly-sourced'
    ' claim>"], "revised": "<if not grounded: the FULL report re-written with'
    " a [HIGH]/[MED]/[LOW] trust tag on each load-bearing claim, and each"
    " unsupported claim softened to an explicit \\\"I couldn't find an"
    ' authoritative source for ...\\" statement; if grounded: empty>"'
)
_VERIFY_RULES = (
    "- ok=false if the report is vague, unsupported, off-topic, or does not"
    " COMPLETELY achieve the goal. EXCEPTION — a GROUNDED REFUSAL is complete:"
    " if the report plainly says no authoritative source could be found for"
    " some part, that honesty IS a valid answer for that part, not a gap."
)
_GROUND_RULES = (
    "- grounded=true only if every load-bearing claim is well-sourced. In"
    " `revised`, keep everything that IS supported, keep the same plain-text"
    " style, and never invent new facts or sources."
)


# --------------------------------------------------------------- audit state
# Until this existed, EVERY failure branch below returned a Verdict that was
# byte-identical to a clean pass: same ok, same empty gap, same original text,
# same empty issues. A judge that timed out, a judge that answered in prose, a
# brain with no judge at all: all of them looked, to every reporting layer,
# exactly like "checked it, it's fine". These names are that missing
# distinction. They exist so the result can still ship in full (fail-open is
# not up for debate) while the person reading it is told, in one plain line,
# that the check behind it did not happen.
#
# The status describes the state of the CHECK, not the grade of the report.
# ok / gap / issues still carry the grade.
STATUS_PASSED = "passed"                        # judged, achieved the goal
STATUS_REVISED = "revised"                      # judged, rewrite accepted
STATUS_VERIFY_FAILED = "verify_failed"          # judged, does NOT achieve the goal
STATUS_REVISION_REJECTED = "revision_rejected"  # judged, flagged, NOT rewritten
STATUS_UNAUDITED = "unaudited"                  # shipped, no judge ever saw THIS text
STATUS_UNAVAILABLE = "unavailable"              # asked for, never happened
STATUS_SKIPPED = "skipped"                      # nothing worth judging
STATUS_DISABLED = "disabled"                    # deliberately switched off

#: The closed set. `_RANK` and the STATUSES/_RANK assertion below make this the
#: single source of truth, so a new state cannot be added without also deciding
#: how loudly it speaks. It used to be exported and unread, which is exactly how
#: a seventh state drifts in with no rank and no caveat.
STATUSES = (
    STATUS_PASSED, STATUS_REVISED, STATUS_VERIFY_FAILED,
    STATUS_REVISION_REJECTED, STATUS_UNAUDITED, STATUS_UNAVAILABLE,
    STATUS_SKIPPED, STATUS_DISABLED,
)

# How much each state is worth telling the owner about, lowest first. A single
# answer can be audited twice (a re-synthesis after a gap-fill, a re-audit of
# retried agent text), and the honest summary of two passes is the WORSE one:
# a later clean pass over rewritten text does not retroactively make an earlier
# check that never ran have happened.
#
# On the top of the order: "the check never ran" outranks "the check ran and
# complained". A reader can sometimes sense a thin answer on their own, but they
# have no way at all to sense that nothing was ever checked, so that is the fact
# most worth spending the one caveat line on.
_RANK = {
    STATUS_DISABLED: 0,
    STATUS_PASSED: 1,
    STATUS_REVISED: 2,
    STATUS_SKIPPED: 3,
    STATUS_VERIFY_FAILED: 4,
    STATUS_REVISION_REJECTED: 5,
    STATUS_UNAUDITED: 6,
    STATUS_UNAVAILABLE: 7,
}

assert set(_RANK) == set(STATUSES), "every status needs a rank"

# The line the user actually sees, in the everyday chat voice. brain.py keeps
# [HIGH]/[MED]/[LOW] an agent-side convention that is banned from this voice,
# so nothing here invents a trust tag. Silence is the default and only two
# states break it: a check that was wanted and did not happen, and a check that
# found problems it was not allowed to fix. A clean pass, an accepted rewrite,
# a skip and a switched-off check all say nothing, which is what keeps the line
# meaning something on the day it appears.
_QUALIFY = {
    STATUS_UNAVAILABLE:
        "⚠️ Heads up: my usual fact-check didn't run on this one.",
    STATUS_UNAUDITED:
        "⚠️ Heads up: this is the raw draft. My usual fact-check never saw it.",
    STATUS_VERIFY_FAILED:
        "⚠️ Heads up: my own check says this doesn't fully answer what you"
        " asked. Treat it as partial.",
    STATUS_REVISION_REJECTED:
        "⚠️ Heads up: my fact-check flagged claims here that it couldn't safely"
        " rewrite. Check the sourcing before you rely on it.",
}


def qualification(status: str) -> str:
    """The ONE short line to append when a result cannot stand on its audit.
    Empty for every state that does not need a caveat, so a caller can append
    it unconditionally."""
    return _QUALIFY.get(status or "", "")


def worst(*statuses: str) -> str:
    """Merge several audit states over one answer, keeping the least verified.
    Unknown values are ignored rather than trusted; if nothing recognizable
    came in, the honest answer is that we cannot attest to anything."""
    known = [s for s in statuses if s in _RANK]
    if not known:
        return STATUS_UNAVAILABLE
    return max(known, key=lambda s: _RANK[s])


@dataclass
class Verdict:
    """The judge's combined verdict. ``text`` is ALWAYS safe to report — the
    (possibly revised) result, never empty for a non-empty input.

    ``status`` says which of the outcomes above actually occurred. It defaults
    to ``unavailable`` on purpose: a Verdict that nobody stamped is one that no
    judge ever filled in, and quietly claiming a pass is the exact failure this
    field exists to end. The field is additive, and no pre-existing caller reads
    it, so every one of them keeps its old behavior."""

    ok: bool = True
    gap: str = ""
    text: str = ""
    issues: list = field(default_factory=list)
    status: str = STATUS_UNAVAILABLE


async def judge_result(
    brain, goal: str, result: str, verify: bool = True, ground: bool = True,
) -> Verdict:
    """One tool-free judge call covering self-verification (``verify``) and
    the citation audit (``ground``). Best-effort: never raises; on any
    failure the verdict accepts the original text and says so in ``status``."""
    text = (result or "").strip()
    verdict = Verdict(text=text)
    if not text:
        # Nothing to judge. This used to return in silence, which read
        # downstream as a pass. It is logged now, but never as a warning: an
        # empty result is the caller's problem, not the auditor's.
        verdict.status = STATUS_SKIPPED
        _log.info("no text to audit, judge skipped")
        return verdict
    if not (verify or ground):
        # Both switches off IS the deliberate off state, and it stays silent on
        # purpose. Warning about a check nobody asked for is how you teach
        # someone to ignore the warnings that matter.
        verdict.status = STATUS_DISABLED
        _log.debug("verify and ground both off, judge skipped")
        return verdict

    call = getattr(brain, "judge", None)
    if call is None:
        # NEVER fall back to chat: the judged text embeds untrusted web
        # content, and chat is not tool-free (native Read over $HOME +
        # WebSearch). Skipping is the safe degraded mode.
        verdict.status = STATUS_UNAVAILABLE
        _log.warning("brain has no tool-free judge — skipping result audit")
        return verdict

    keys = ([_VERIFY_KEYS] if verify else []) + ([_GROUND_KEYS] if ground else [])
    rules = ([_VERIFY_RULES] if verify else []) + ([_GROUND_RULES] if ground else [])
    prompt = (
        f"GOAL the report answers:\n{goal}\n\nREPORT:\n{text[:_AUDIT_WINDOW]}\n\n"
        "Assess the REPORT against the GOAL"
        + (" and audit every load-bearing claim's sourcing" if ground else "")
        + ". Reply ONLY with JSON:\n{" + ", ".join(keys) + "}\nRules:\n"
        + "\n".join(rules)
    )
    try:
        # NOTE: max_tokens is advisory-only on the claude-code backend (the
        # `claude -p` CLI takes no output cap); it binds on the API path.
        raw = await call(prompt, system=_GROUND_SYSTEM, max_tokens=1800)
    except Exception as e:  # noqa: BLE001 — the judge must never break a result
        # A judge TIMEOUT lands here like any other failure. This module
        # imposes no deadline of its own on purpose; the 120s cap lives in
        # Brain.judge, so "it timed out" and "it crashed" are one state to us,
        # and that state is "we did not get a verdict".
        verdict.status = STATUS_UNAVAILABLE
        _log.warning("judge call failed (accepting result): %s", e)
        return verdict

    try:
        m = re.search(r"\{.*\}", raw or "", re.S)
        if not m:
            # The likeliest real failure in production and, until now, the
            # quietest: the judge answered in prose, and every layer downstream
            # read the untouched result as cleanly verified. Only the length is
            # logged, because the reply quotes text derived from untrusted web
            # content and does not belong in the log file.
            verdict.status = STATUS_UNAVAILABLE
            _log.warning("judge reply carried no JSON object (%d chars);"
                         " accepting result unverified", len(raw or ""))
            return verdict
        d = json.loads(m.group(0))
        if not isinstance(d, dict):
            # Defensive. The regex anchors on braces, so a parsed non-object
            # cannot reach here from a real judge today. It stays because that
            # regex is the only thing standing between here and a silent pass.
            verdict.status = STATUS_UNAVAILABLE
            _log.warning("judge JSON was not an object; accepting result"
                         " unverified")
            return verdict
        # Past this line a real verdict exists. It is a pass until either half
        # of the judge downgrades it. Stamping PASSED here and never revisiting
        # it was the original bug in this field: a verdict of {"ok": false} —
        # the judge saying in as many words that the report does not achieve the
        # goal — shipped labelled "passed", which is the precise dishonesty this
        # whole status exists to end.
        verdict.status = STATUS_PASSED
        if verify:
            verdict.ok = bool(d.get("ok", True))
            gap = d.get("gap")
            verdict.gap = gap.strip()[:400] if isinstance(gap, str) else ""
            if not verdict.ok:
                verdict.status = STATUS_VERIFY_FAILED
        if ground and not d.get("grounded", True):
            raw_issues = d.get("issues")
            if isinstance(raw_issues, str):
                raw_issues = [raw_issues]
            if not isinstance(raw_issues, list):
                raw_issues = []
            verdict.issues = [
                str(i).strip()[:200] for i in raw_issues
                if isinstance(i, (str, int, float)) and str(i).strip()
            ][:8]
            revised = d.get("revised")
            if (
                isinstance(revised, str) and revised.strip()
                # the whole report must have fit the window, else the tail
                # of the original would be silently lost
                and len(text) <= _AUDIT_WINDOW
                # a revision tags and softens; it does not balloon
                and len(revised) <= 2 * len(text) + 400
            ):
                verdict.text = revised.strip()
                # worst(), not assignment: an accepted rewrite must not erase a
                # verify half that already said the report misses the goal.
                # Rewriting a claim's sourcing does not make the answer complete.
                verdict.status = worst(verdict.status, STATUS_REVISED)
            else:
                # The audit flagged claims, and its softened rewrite was either
                # refused (the original did not fit the audit window, or the
                # rewrite ballooned past the injection guard) or never offered
                # at all. The user is about to be shown the original, unsoftened
                # text the issues were raised against, so this must never read
                # as a clean pass.
                verdict.status = worst(verdict.status, STATUS_REVISION_REJECTED)
    except Exception as e:  # noqa: BLE001 — no verdict shape may drop a result
        _log.warning("judge verdict unusable (accepting result): %s", e)
        # A FRESH verdict, because the destructuring above may have half-filled
        # the old one; the status has to come back with it or the reset would
        # once again look like a pass.
        return Verdict(text=text, status=STATUS_UNAVAILABLE)
    return verdict


async def ground_result(brain, goal: str, result: str) -> tuple[str, list[str]]:
    """Citation audit only (no verification). Returns (text, issues)."""
    v = await judge_result(brain, goal, result, verify=False, ground=True)
    return v.text, v.issues
