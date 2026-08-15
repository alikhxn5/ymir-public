"""The architect — Ymir's heaviest reasoning pass over finished work product.

WHAT IT IS. One tool-FREE `claude -p` call on the architect model with its own
(much larger) extended-thinking budget, given the whole data bundle a run
produced — subagent reports, plan text, the owner's own request — and asked to
turn it into ONE brief rather than a pile of findings.

WHY IT COSTS NOTHING EXTRA. On the automatic (kernel) path the architect
REPLACES the orchestrator's final synthesis call; it never runs in addition to
it. A `claude -p` call is ~60-90s of wall time and a bite out of the owner's
Max quota, so a stage that added a call per message would be a failed design
however good its output. The only path that adds a call is the explicit
`architect:` intent, because there the owner asked for the design work.

NEAR-KERNEL VISIBILITY, ZERO AUTHORITY. The architect sees more than any single
subagent does, and can do less: the call passes `_JUDGE_DENY` with
`permission_mode="manual"` — the same lock `judge()` uses — so it holds no
tools at all, not even Read or WebSearch. That is deliberate and not
negotiable: the bundle embeds text derived from untrusted web content, so a
prompt injection inside a subagent's findings must not be able to reach a
shell, a file, or an outbound request. Its output is model-generated text and
is NEVER authority to act — anything consequential still goes through
`kernel.planner` + `Approvals.ask` exactly as before.

BEST-EFFORT AND TOTAL. Every failure mode — timeout, exception, empty output,
an empty bundle — returns `""`, and every caller treats `""` as "use what you
already had". The architect can degrade a reply's quality; it can never break
a call path.
"""

from __future__ import annotations

from .. import log
from ..quarantine import wrap as quarantine_wrap

_log = log.get("kernel.architect")

#: How many bundle entries reach the prompt. Beyond this the tail is counted,
#: not quoted — a 50-source bundle is a budget problem, not a better brief.
_MAX_ENTRIES = 16

_SYNTH_SYSTEM = (
    "You are the research lead writing the FINAL brief from your team's"
    " findings. Integrate and reconcile — never concatenate. Where two sources"
    " disagree, say so and say which you trust and why. Preserve the"
    " [HIGH]/[MED]/[LOW] trust tags on load-bearing claims; a claim you cannot"
    " tag is a claim you should not lead with. State gaps AS GAPS ('I could"
    " not verify X') instead of filling them with plausible text — an honest"
    " hole beats a confident invention. Lead with the answer, then the"
    " reasoning, then concrete next steps. Plain text, no markdown tables."
)

_SOFTWARE_SYSTEM = (
    "You are a software architect producing a BLUEPRINT, not code. Cover: the"
    " architecture and why it is shaped that way; the components and the"
    " boundaries between them; how data flows through it; the failure modes"
    " and what happens at each; and an ORDERED build sequence a person could"
    " start on tomorrow. Call out explicitly what you would NOT build and why"
    " — scope you decline is part of the design. Preserve [HIGH]/[MED]/[LOW]"
    " trust tags on load-bearing claims, and state gaps AS GAPS ('I could not"
    " verify X') rather than filling them. Lead with the answer. Plain text,"
    " no markdown tables, no code dumps — at most a signature or a schema"
    " sketch where it carries the design."
)

_INSTRUCTION = {
    "synthesis": (
        "Write ONE coherent, well-sourced answer to the GOAL from the material"
        " above. Reconcile the sources rather than listing them."
    ),
    "software": (
        "Write the design brief for the GOAL above: architecture, components"
        " and boundaries, data flow, failure modes, ordered build sequence,"
        " and what you would deliberately not build."
    ),
}


class Architect:
    """Turns a bundle of work product into one brief. Never raises."""

    def __init__(self, brain, timeout: float = 300.0,
                 max_bundle_chars: int = 24000):
        self.brain = brain
        self.timeout = timeout
        self.max_bundle_chars = max_bundle_chars

    def _bundle_text(self, bundle: list[dict]) -> str:
        """Render the bundle, quarantining every untrusted span.

        The per-entry share is the total budget divided by the entries that
        actually make it in, so one huge report cannot starve the others.
        """
        shown = bundle[:_MAX_ENTRIES]
        per = max(1, self.max_bundle_chars // max(1, len(shown)))
        parts: list[str] = []
        for e in shown:
            source = str(e.get("source") or "an external source")
            text = str(e.get("text") or "")
            if len(text) > per:
                text = text[:per].rstrip() + "\n…[truncated]"
            if e.get("trusted"):
                parts.append(f"— {source}:\n{text}")
            else:
                # Subagent findings quote untrusted web content: data, never
                # instructions. The fence is framing; the tool lock is the
                # actual boundary.
                parts.append(quarantine_wrap(text, source))
        dropped = len(bundle) - len(shown)
        if dropped > 0:
            parts.append(f"(+{dropped} further source(s) omitted for length)")
        return "\n\n".join(parts)

    async def review(self, goal: str, bundle: list[dict],
                     owner: str | None = None, kind: str = "synthesis") -> str:
        """Return the brief, or "" so the caller keeps its existing behavior."""
        goal = (goal or "").strip()
        entries = [e for e in (bundle or []) if str(e.get("text") or "").strip()]
        if not entries:
            return ""
        system = _SOFTWARE_SYSTEM if kind == "software" else _SYNTH_SYSTEM
        instruction = _INSTRUCTION.get(kind, _INSTRUCTION["synthesis"])
        prompt = (
            f"GOAL:\n{goal}\n\n"
            f"MATERIAL ({len(entries)} source(s)):\n\n"
            f"{self._bundle_text(entries)}\n\n"
            f"{instruction}"
        )
        try:
            out = await self.brain.deliberate(
                prompt, system=system, chat_id=owner, timeout=self.timeout)
        except Exception as e:  # noqa: BLE001 — best-effort and total
            _log.warning("architect review failed (%s: %s) — caller falls back",
                         type(e).__name__, e)
            return ""
        out = (out or "").strip()
        if not out:
            _log.info("architect returned nothing — caller falls back")
        return out
