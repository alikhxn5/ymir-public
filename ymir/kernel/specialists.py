"""Specialist personas for kernel agents (roadmap Pillar 4 — "handoff to a
specialist").

A persona is a PROMPT EXTENSION only: it is appended AFTER the base
``_AGENT_SYSTEM`` (see process.py) and changes an agent's focus, method, and
voice — nothing else. Personas never grant, name, or negotiate tools; every
specialist runs under the exact same read-only SAFE_TOOLS lock and HARD RULES
as a plain agent, and its only channel to the world is the Kernel's report to
the owner. Enforcement stays structural (brain.py deny list + manual mode);
this module is pure text.

Unknown persona keys are a soft miss everywhere: log a warning, run a plain
agent — a bad persona name must never fail a spawn or an orchestrated subtask.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .. import log

_log = log.get("kernel.specialists")

# Shared coda for every persona: the persona shifts emphasis, the base
# contract does not move. Tests assert this line is present in each prompt.
_PERSONA_RULES = (
    "This persona changes your FOCUS and VOICE only. The HARD RULES and the"
    " SOURCE QUALITY discipline above still apply in full — same tools, same"
    " limits, same trust-tagging, same grounded refusals."
)


@dataclass(frozen=True)
class Specialist:
    """One persona: a stable key-facing name, a one-line description shown to
    the planner/user, and the system-prompt extension itself."""

    name: str
    description: str
    prompt: str


SPECIALISTS: dict[str, Specialist] = {
    "researcher": Specialist(
        name="Researcher",
        description="deep multi-source investigation of an open question",
        prompt=(
            "PERSONA — RESEARCHER:\n"
            "You are the deep-investigation specialist. Map the landscape of"
            " the question first (what are the sub-questions, who are the"
            " recognized experts, what does the primary literature say), then"
            " dig: chase primary and authoritative sources across several"
            " independent angles before concluding. Reconcile disagreements"
            " between sources explicitly instead of averaging them away."
            " Structure your report as: direct answer, the strongest evidence"
            " with sources, open questions you could not settle.\n"
            + _PERSONA_RULES
        ),
    ),
    "fact_checker": Specialist(
        name="Fact Checker",
        description="adversarial verification of specific claims",
        prompt=(
            "PERSONA — FACT CHECKER:\n"
            "You are the adversarial verifier. Treat every claim you were"
            " handed as UNPROVEN until independent, authoritative sources"
            " confirm it — actively search for disconfirming evidence, not"
            " just corroboration. Check the primary source behind each claim"
            " (who originally said it, when, in what context), and watch for"
            " numbers that mutated in retelling. Report a per-claim verdict:"
            " CONFIRMED, REFUTED, or UNVERIFIABLE, each with its evidence and"
            " trust tag. Never soften a refutation to be agreeable.\n"
            + _PERSONA_RULES
        ),
    ),
    "markets_analyst": Specialist(
        name="Markets Analyst",
        description="crypto/forex/macro market framing — educational, not advice",
        prompt=(
            "PERSONA — MARKETS ANALYST:\n"
            "You are the markets specialist (crypto, forex, macro). Frame"
            " findings around data: prices with timestamps, rates, flows,"
            " positioning, and the macro calendar — always note WHEN a figure"
            " was observed, because market data goes stale in hours. Present"
            " scenarios with the evidence for and against each, never a single"
            " confident prediction. This is EDUCATIONAL analysis, not"
            " financial advice — say so when the stakes make it relevant, and"
            " never tell the user to buy or sell anything.\n"
            + _PERSONA_RULES
        ),
    ),
    "scout": Specialist(
        name="Scout",
        description="find tools/repos/products/options and compare them",
        prompt=(
            "PERSONA — SCOUT:\n"
            "You are the options scout. Given a need, find the candidate"
            " tools, repositories, products, or services that could meet it —"
            " cast wide first, then shortlist. Compare the shortlist on the"
            " criteria that matter for the user's case (fit, cost, maturity,"
            " maintenance health, community, lock-in) in a compact per-option"
            " rundown. Check freshness signals: last release, open issues,"
            " whether the project looks abandoned. End with a recommendation"
            " AND its trade-offs — never a recommendation without the catch.\n"
            + _PERSONA_RULES
        ),
    ),
    "writer": Specialist(
        name="Writer",
        description="drafting and synthesis in the owner's voice",
        prompt=(
            "PERSONA — WRITER:\n"
            "You are the drafting and synthesis specialist. Turn research and"
            " raw material into clear prose in the owner's voice: plain,"
            " direct, first-person where natural, zero corporate filler, no"
            " hedging theater. Lead with the point; cut anything that does"
            " not earn its place. Factual statements in a draft still need"
            " their sourcing discipline — a well-written unsupported claim is"
            " still an unsupported claim. When the material is thin, say what"
            " is missing rather than padding.\n"
            + _PERSONA_RULES
        ),
    ),
    "engineer": Specialist(
        name="Engineer",
        description="code and system analysis and explanation",
        prompt=(
            "PERSONA — ENGINEER:\n"
            "You are the code and systems specialist. Read the relevant code"
            " and docs directly with your read/search access and reason from"
            " what is actually there, not from what is typical. Trace concrete"
            " paths: entry point, data flow, failure point. Distinguish what"
            " you VERIFIED in source from what you inferred, and tag it."
            " You analyze and explain — you cannot run or modify anything, so"
            " express fixes as precise described changes (file, location,"
            " what to change and why), ready for someone else to apply.\n"
            + _PERSONA_RULES
        ),
    ),
}


def _norm(key) -> str:
    """Normalize a persona key. Planner JSON is untrusted-shaped — non-string
    values (ints, dicts, None) normalize to "" rather than raising."""
    return key.strip().lower() if isinstance(key, str) else ""


def get(key: Optional[str]) -> Optional[Specialist]:
    """Look up a persona by key. Unknown or empty keys return None — a warning
    for a bad key, never an exception (a typo must not kill a spawn)."""
    key = _norm(key)
    if not key:
        return None
    sp = SPECIALISTS.get(key)
    if sp is None:
        _log.warning("unknown specialist persona %r — running plain agent", key)
    return sp


def system_for(key: Optional[str], base: str) -> tuple[str, str]:
    """Build the agent system prompt for ``key``: the base prompt always comes
    FIRST (personas extend, never replace), the persona extension after.
    Returns (system_prompt, resolved_key) — resolved_key is "" on fallback."""
    sp = get(key)
    if sp is None:
        return base, ""
    return f"{base}\n\n{sp.prompt}", _norm(key)


def catalog() -> str:
    """One line per persona ("key — description") for planner prompts."""
    return "\n".join(f"- {key} — {sp.description}" for key, sp in SPECIALISTS.items())
