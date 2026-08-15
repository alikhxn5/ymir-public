"""verify — a self-verification gate for agent results (roadmap Pillar 1).

Anthropic's long-running-agent harness recommends mandatory self-verification
before an agent marks work "done". Crucially this is a *grounding* check —
"does the result actually achieve the goal, with evidence?" — not open-ended
self-correction of reasoning (which the research shows DEGRADES quality without
an external signal). It is fail-open: if the check itself errors, we accept the
result rather than block a real answer.
"""

from __future__ import annotations

import json
import re

from .. import log

_log = log.get("kernel.verify")

_VERIFY_SYSTEM = (
    "You are a strict verifier. You judge whether a result achieves a stated"
    " goal, backed by evidence. You output ONLY a JSON object, nothing else."
)

# Kept as a module constant so the Pillar-5 prompt-discipline tests can guard
# the grounded-refusal exception: honesty about a missing source must count as
# complete, or the verify gate would punish refusals into confident guesses.
_VERIFY_PROMPT_RULES = (
    "Strictly assess whether the RESULT genuinely and COMPLETELY achieves the"
    " GOAL, with claims backed by evidence/sources where that matters. Reply"
    ' ONLY with JSON: {"ok": true|false, "gap": "<if not ok, the ONE specific'
    ' missing piece or unsupported claim to fix; else empty>"}. Mark ok=false'
    " if it is vague, unsupported, off-topic, or incomplete. EXCEPTION — a"
    " GROUNDED REFUSAL is complete: if the result plainly says no"
    " authoritative source could be found for some part, that honesty IS a"
    " valid answer for that part; do not mark it as a gap."
)


async def verify_result(brain, goal: str, result: str) -> tuple[bool, str]:
    """Return (ok, gap). ok=False means the result is incomplete/unsupported and
    ``gap`` names the specific missing piece to address on a retry. Best-effort:
    returns (True, "") if the verifier call fails, so it never blocks a result."""
    text = (result or "").strip()
    if not text:
        return False, "the result was empty"

    prompt = f"GOAL:\n{goal}\n\nRESULT PRODUCED:\n{text[:3500]}\n\n{_VERIFY_PROMPT_RULES}"
    # ONLY the tool-free judge — never chat: the verified text embeds untrusted
    # web content and chat is not tool-free (native Read over $HOME +
    # WebSearch); see brain._JUDGE_DENY. A brain without judge skips
    # verification (fail-open), it does not downgrade.
    call = getattr(brain, "judge", None)
    if call is None:
        _log.warning("brain has no tool-free judge — accepting result unverified")
        return True, ""
    try:
        raw = await call(prompt, system=_VERIFY_SYSTEM, max_tokens=300)
    except Exception as e:  # noqa: BLE001 — verification must never break a result
        _log.warning("verify call failed (accepting result): %s", e)
        return True, ""

    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return True, ""
    try:
        d = json.loads(m.group(0))
    except (ValueError, json.JSONDecodeError):
        return True, ""
    return bool(d.get("ok", True)), str(d.get("gap", "")).strip()[:400]
