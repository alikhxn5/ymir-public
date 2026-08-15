"""planner — plan-before-execute for kernel goals (roadmap Pillars 1 + 2).

Three jobs, all of them CHEAP. Ymir runs only on the Max plan via headless
`claude -p`, where one LLM call costs ~60-90s of wall time and a slice of the
user's quota, so a planning layer that fired an extra call per request would
roughly double the latency of everything. Nothing in this module calls the
brain. It is pure Python: string analysis, defensive JSON shaping, and text
rendering. The one judgment that genuinely needs a model (is this goal
well-specified? what is the sequence?) rides the planner call the orchestrator
ALREADY makes — see ``build_plan`` and ``ymir.kernel.orchestrator``.

  1. **triage(goal)** — deterministic signals: is the goal narrow (skip the
     planner call entirely), does it look multi-step, does it look
     underspecified, does it name a consequential action. Free.

  2. **build_plan(raw, goal)** — turn the planner call's JSON into a bounded,
     validated ``Plan``: at most a handful of one-line steps, plus the
     first-step sanity gate (``check_first_step``) and the empirical gate on
     what step 1 actually returned (``check_step_result``). A plan that is
     itself a research project defeats the purpose, so plans are hard-capped.

  3. **The dry-run / state-the-action layer** — ``Action`` + ``preview_text``
     + ``confirm``. Ymir states EXACTLY what it is about to do (which
     recipient, how much, which files) BEFORE the existing fail-closed
     approval gate (``ymir.approval``) asks for a yes. This module does not
     replace, wrap, or weaken that gate: it renders the sentence the owner is
     approving, then delegates the yes/no to ``Approvals.ask`` unchanged.

Security posture:
  * A plan is MODEL-GENERATED TEXT derived from a goal that may itself quote
    untrusted content. It is therefore never authority to act: every step is
    classified (``classify``) and any step naming a consequential action is
    STRIPPED from what an agent ever sees and surfaced to the owner instead.
    Combined with the read/research-only SAFE_TOOLS lock, a plan cannot become
    a channel for privileged action.
  * Preview values are model- or content-derived too, so every rendered value
    is flattened to one sanitized line and the approval framing ("reply YES")
    is neutralized inside it — a hostile value cannot forge the gate.
  * Every helper is best-effort and total: no shape of planner JSON, and no
    hostile string, may raise. Failure always degrades to "no plan", which is
    the pre-existing behavior.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional

from .. import log

_log = log.get("kernel.planner")

# --------------------------------------------------------------------- bounds
# A plan must be readable in one text message and must not become a project of
# its own. These are hard caps applied to model output, not suggestions.
MAX_STEPS = 4
MAX_STEP_CHARS = 160
MAX_QUESTION_CHARS = 220
MAX_ASSUMPTION_CHARS = 200
# Below this, a step-1 result is treated as "the first step did not hold up"
# and the rest of the plan is NOT committed to.
MIN_STEP_RESULT_CHARS = 80
# A goal this short, with no breadth/sequence/ambiguity signal, is handled on
# the fast path — no planner call at all.
NARROW_MAX_WORDS = 8


# ------------------------------------------------------------------- signals

# Breadth / multi-part markers. Presence of ANY of these blocks the fast path,
# so the (already-budgeted) planner call runs and makes the real judgment. The
# list is deliberately generous: a false positive here costs nothing (it is
# exactly today's behavior), a false negative would skip planning.
_BREADTH = re.compile(
    r"\b(broad|angles?|compare|comparison|contrast|vs\.?|versus|across|every|"
    r"all\s+the|options?|alternatives?|landscape|best|worst|top|cheapest|"
    r"pros|cons|trade-?offs?|deep[\s-]?dive|research|investigate|survey|"
    r"overview|multiple|several|each|different|various|list|rank|review|"
    r"strategy|approach|guide|framework|roadmap|plan\s+for)\b"
    r"|\bhow\s+(should|do|can|would|might|could)\s+(i|we|you)\b",
    re.I,
)

# A goal is only "narrow" if it reads like a bounded lookup (or is very short).
# Whitelisting the shape is deliberate: the cost of a false NEGATIVE here is
# zero (the normal planner call runs, exactly as before), while a false
# POSITIVE would skip a fan-out that was genuinely worth it.
_LOOKUP_HEAD = re.compile(
    r"^\s*(who|what|when|where|which|whose|is|are|was|were|does|do|did|can|"
    r"define|explain\s+what|how\s+(much|many|long|old|far|tall|big|fast))\b",
    re.I,
)

# Sequencing markers — the goal describes an ORDER, so later work depends on
# earlier work. This is the signal that a first-step check is meaningful.
_SEQUENCE = re.compile(
    r"\b(then|after\s+that|afterwards?|next|finally|lastly|first|second|third|"
    r"once\s+(?:you|that|we|i)|followed\s+by|step\s*\d|before\s+that|"
    r"and\s+use\s+(?:it|that|the)|based\s+on\s+(?:that|it))\b"
    r"|(?:^|\n)\s*\d[.)]\s",
    re.I,
)

# Conjunctions that make a goal multi-part even without an explicit order.
_MULTIPART = re.compile(r"[;\n]|,\s*(?:and|then|also)\b|\band\s+(?:also|then)\b", re.I)

# A fan-out subtask must stand on its own. These phrases make one worker depend
# on another worker's output, which turns a parallel swarm into an error
# amplifier. This is deliberately narrow: a false positive costs only the
# fan-out optimization and falls back to the existing single/ordered path.
_DEPENDENT_SUBTASK = re.compile(
    r"^\s*(?:then|next|after(?:wards?)?|once)\b"
    r"|\b(?:using|use|based\s+on|depending\s+on|after|once)\b.{0,60}"
    r"\b(?:result|finding|output|answer|analysis|report|step|research)\b"
    # Common anaphoric planner phrasing that states the same dependency
    # without saying "using the result": "what the first worker finds",
    # "identified by the first subtask", "collected by the other agents".
    r"|\b(?:first|previous|prior|earlier|other|another)\s+"
    r"(?:workers?|agents?|subtasks?|tasks?|steps?)\b",
    re.I,
)

# Underspecification tells. These only ever BLOCK the fast path (they push the
# goal onto the normal, already-paid-for planner call, which is the component
# actually qualified to judge clarity) — they never by themselves trigger a
# clarify, so a false positive costs nothing.
_VAGUE_HEAD = re.compile(
    r"^\s*(fix|do|handle|deal\s+with|sort\s+out|take\s+care\s+of|update|"
    r"change|make|redo|improve|clean\s+up|finish)\s+"
    r"(it|that|this|them|those|these|things?|stuff|mine|ours)\b",
    re.I,
)
_VAGUE_ANY = re.compile(
    r"\b(the\s+thing|that\s+thing|some\s+stuff|somehow|whatever|"
    r"you\s+know\s+what\s+i\s+mean|as\s+usual|like\s+last\s+time)\b|\betc\b",
    re.I,
)

# Consequential-action verbs, by category. Matched only at the HEAD of a
# clause (see classify) so "compare the best email clients" is research, while
# "email the comparison to Jane" is an action.
_CONSEQUENCE_HEAD: tuple[tuple[str, re.Pattern], ...] = (
    ("send", re.compile(
        r"^(?:please\s+|go\s+ahead\s+and\s+)?(send|email|e-mail|mail|text|"
        r"message|dm|reply|respond|forward|notify|call|ping|post|tweet|"
        r"publish|comment)\b", re.I)),
    ("spend", re.compile(
        r"^(?:please\s+|go\s+ahead\s+and\s+)?(buy|purchase|order|pay|spend|"
        r"checkout|check\s+out|subscribe|renew|refund|charge|transfer|wire|"
        r"invest|bid|place\s+an?\s+order|book)\b", re.I)),
    ("settings", re.compile(
        r"^(?:please\s+|go\s+ahead\s+and\s+)?(delete|remove|uninstall|revoke|"
        r"rotate|reset|disable|enable|deploy|restart|reboot|shut\s*down|drop|"
        r"wipe|format|overwrite|rename|move|install|configure|set\s+the\s+"
        r"(?:setting|config|password|key|token))\b", re.I)),
    ("share", re.compile(
        r"^(?:please\s+|go\s+ahead\s+and\s+)?(share|upload|make\s+public|"
        r"invite|grant|expose|sync|push)\b", re.I)),
)

_CLAUSE_SPLIT = re.compile(
    r"[.;\n]+|\s+(?:and\s+then|then|and|after\s+that|,\s*then)\s+", re.I
)

# Steps that do no work — a plan whose first step is one of these is a bad
# plan, not a cheap one.
_NOOP_STEP = re.compile(
    r"^(understand|clarify|think\s+about|consider|reflect|plan\b|prepare|"
    r"get\s+started|begin\b|start\s+by\s+(?:thinking|understanding)|"
    r"read\s+the\s+(?:goal|question|request)|"
    r"analy[sz]e\s+the\s+(?:goal|question|request))\b",
    re.I,
)

# A step that opens with one of these is doing real read/research work.
_RESEARCH_VERB = re.compile(
    r"^(find|identify|search|look\s+up|gather|collect|check|verify|read|list|"
    r"compare|evaluate|assess|measure|survey|map|trace|summari[sz]e|quantify|"
    r"locate|scan|audit|cross-?check|research|determine|establish|confirm|"
    r"estimate|extract)\b",
    re.I,
)

_STOPWORDS = frozenset(
    "the a an and or of for to in on at by with from into about that this"
    " what which how why when where should would could best most more than"
    " over under between across your their my our its it is are was were be"
    " been being do does did doing have has had can will just also very".split()
)

# Failure/refusal shapes in a step result — these are not findings.
_NO_RESULT = re.compile(
    r"^\s*(i\s+(?:can'?t|cannot|could\s*n'?t|was\s+unable|don'?t\s+have)|"
    r"unable\s+to|no\s+results?|nothing\s+found|error[:\s]|failed\b|"
    r"\(no\s+result)", re.I,
)


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def one_line(text, limit: int = MAX_STEP_CHARS) -> str:
    """Flatten any value to a single, bounded, printable line.

    Applied to every model- or content-derived string this module renders or
    re-injects. Control characters and newlines are collapsed (a value cannot
    open a new structural line), and the approval gate's own framing is
    neutralized so a hostile value cannot forge a "reply YES" instruction.
    """
    s = " ".join(str(text if text is not None else "").split())
    s = "".join(ch for ch in s if ch == " " or ch.isprintable())
    s = re.sub(r"(?i)\breply\s+(yes|no)\b", "[reply-instruction removed]", s)
    s = s.replace("⚠", "")
    s = s.strip()
    if len(s) > limit:
        s = s[: max(0, limit - 1)].rstrip() + "…"
    return s


# ----------------------------------------------------------------- classify

def classify(text: str) -> str:
    """Consequence category of ``text`` ("send"/"spend"/"settings"/"share"),
    or "" for read-only work.

    Only a CLAUSE-LEADING verb counts, which is what separates "compare the
    best email clients" (research) from "email the comparison to Jane"
    (an action). Never raises.
    """
    try:
        for clause in _CLAUSE_SPLIT.split(text or ""):
            c = clause.strip().lstrip("-*•0123456789.) \t").strip()
            if not c:
                continue
            head = " ".join(c.split()[:4])
            for kind, pat in _CONSEQUENCE_HEAD:
                if pat.search(head):
                    return kind
    except Exception:  # noqa: BLE001 — classification must never break a run
        _log.warning("classify failed; treating as read-only")
    return ""


@dataclass
class Triage:
    """Deterministic, zero-cost read of a goal."""

    narrow: bool = False
    multi_step: bool = False
    # Ordered is deliberately separate from multi_step: semicolons/newlines and
    # "and also" make a goal multipart, but do not make one part depend on the
    # other. Only explicit sequence language may veto parallel fan-out.
    ordered: bool = False
    unclear: bool = False
    consequence: str = ""

    @property
    def fast_path(self) -> bool:
        """True when the goal is short, single-part, unambiguous and
        read-only — no planner call is worth 60-90s for it."""
        return (
            self.narrow
            and not self.multi_step
            and not self.unclear
            and not self.consequence
        )


def triage(goal: str) -> Triage:
    """Cheap signals for whether plan-first should engage at all. Free."""
    g = (goal or "").strip()
    if not g:
        return Triage()
    try:
        wc = len(_words(g))
        ordered = bool(_SEQUENCE.search(g))
        multi = bool(ordered or _MULTIPART.search(g))
        unclear = bool(_VAGUE_HEAD.search(g) or _VAGUE_ANY.search(g))
        narrow = (
            wc <= NARROW_MAX_WORDS
            # Whitelist the SHAPE, not just the length: a short goal that is
            # not a bounded lookup ("price my inventory") may still deserve a
            # plan, and a missed fast path costs nothing — it is exactly the
            # pre-plan-first path.
            and bool(_LOOKUP_HEAD.match(g))
            and not _BREADTH.search(g)
            and not multi
            and "," not in g
            and g.count("?") <= 1
        )
        return Triage(narrow=narrow, multi_step=multi, ordered=ordered,
                      unclear=unclear, consequence=classify(g))
    except Exception:  # noqa: BLE001
        _log.warning("triage failed; taking the normal planning path")
        return Triage()


# --------------------------------------------------------------------- plan

@dataclass
class Plan:
    """A bounded, validated plan. Every field is already sanitized."""

    steps: list = field(default_factory=list)          # list[str]
    fan_out: bool = False
    subtasks: list = field(default_factory=list)       # list[dict]
    sequential: bool = False
    clear: bool = True
    question: str = ""
    assumption: str = ""
    # Consequential steps stripped out of the executable plan: [(step, kind)].
    held: list = field(default_factory=list)
    reason: str = ""

    @property
    def multi_step(self) -> bool:
        """True when there is a real, ordered plan to execute step-wise."""
        return self.sequential and len(self.steps) >= 2

    def as_text(self, limit: int = 4) -> str:
        """One text-message-sized rendering of the plan."""
        lines = []
        if self.steps:
            lines += [f"{i}. {s}" for i, s in enumerate(self.steps[:limit], 1)]
        elif self.subtasks:
            lines += [f"• {one_line(st.get('task', ''))}"
                      for st in self.subtasks[:limit]]
        for step, kind in self.held[:2]:
            lines.append(f"⏸ held ({kind}, needs your OK): {step}")
        if not self.clear and self.question:
            lines.append(f"❓ open: {self.question}")
        return "\n".join(lines)


def _clean_steps(raw, goal: str, max_steps: int) -> tuple[list, list]:
    """Normalize model steps → (executable_steps, held_consequential_steps)."""
    steps: list = []
    held: list = []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return steps, held
    seen = set()
    for item in raw:
        if isinstance(item, dict):
            item = item.get("step") or item.get("task") or item.get("text") or ""
        s = one_line(item)
        # Drop the model's own numbering; we render our own.
        s = re.sub(r"^\s*(?:step\s*)?\d+\s*[.)\-:]\s*", "", s, flags=re.I).strip()
        if not s or len(s) < 4:
            continue
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        kind = classify(s)
        if kind:
            # A plan NEVER carries authority to act: a consequential step is
            # removed from what any agent will see and surfaced to the owner.
            held.append((s, kind))
            _log.info("plan step held (%s): %s", kind, s[:80])
            continue
        steps.append(s)
        if len(steps) >= max_steps:
            break
    return steps, held


def _clean_subtasks(raw, max_subtasks: int = 5) -> tuple[list, list, bool]:
    """Normalize planner subtasks and detect a dependent/unsafe topology.

    Returns ``(subtasks, held, dependent)``. Consequential subtasks are held
    for owner approval exactly like consequential plan steps; duplicate or
    empty tasks disappear. A dependency marker does not discard the work — it
    merely forces the caller onto the centralized single/ordered path.
    """
    if not isinstance(raw, list):
        return [], [], False
    subtasks: list[dict] = []
    held: list[tuple[str, str]] = []
    seen: set[str] = set()
    dependent = False
    for item in raw:
        if isinstance(item, dict):
            task = one_line(
                item.get("task") or item.get("step") or item.get("text") or "",
                400,
            )
            persona = one_line(item.get("persona") or "", 80)
            subtask_id = one_line(item.get("id") or "", 80)
            raw_dependencies = item.get("depends_on")
        else:
            task = one_line(item, 400)
            persona = ""
            subtask_id = ""
            raw_dependencies = None
        if not task:
            continue
        key = task.casefold()
        if key in seen:
            continue
        seen.add(key)
        kind = classify(task)
        if kind:
            held.append((task, kind))
            continue
        dependencies: list[str] = []
        if isinstance(raw_dependencies, str):
            raw_dependencies = [raw_dependencies]
        if isinstance(raw_dependencies, list):
            dep_seen: set[str] = set()
            for value in raw_dependencies:
                dep = one_line(value, 80)
                if dep and dep.casefold() not in dep_seen:
                    dependencies.append(dep)
                    dep_seen.add(dep.casefold())
        dependent = bool(
            dependent or dependencies or _DEPENDENT_SUBTASK.search(task)
        )
        subtask = {"task": task}
        if persona:
            subtask["persona"] = persona
        if subtask_id:
            subtask["id"] = subtask_id
        if dependencies:
            subtask["depends_on"] = dependencies
        subtasks.append(subtask)
        if len(subtasks) >= max_subtasks:
            break
    return subtasks, held, dependent


def build_plan(raw: dict, goal: str = "", max_steps: int = MAX_STEPS) -> Plan:
    """Shape one planner-call JSON blob into a bounded ``Plan``.

    Totally defensive: any shape (None, a list, nested junk, hostile strings)
    yields a usable Plan. A Plan with no steps and ``clear=True`` reproduces
    the pre-plan-first behavior exactly, which is the safe degraded mode.
    """
    plan = Plan()
    if not isinstance(raw, dict):
        return plan
    try:
        plan.steps, plan.held = _clean_steps(raw.get("steps"), goal, max_steps)
        plan.subtasks, held_subtasks, dependent = _clean_subtasks(
            raw.get("subtasks")
        )
        plan.held.extend(held_subtasks)
        # Topologies are mutually exclusive. Explicit sequence language in the
        # owner's goal is a deterministic veto even when the model planner
        # incorrectly labels the work parallel.
        sequence_signal = triage(goal).ordered if goal else False
        plan.sequential = bool(raw.get("sequential")) or sequence_signal
        requested_fan_out = bool(raw.get("fan_out"))
        plan.fan_out = bool(
            requested_fan_out
            and not plan.sequential
            and not dependent
            and len(plan.subtasks) >= 2
        )
        # `clear` defaults to True: a planner that says nothing about clarity
        # must never trigger a clarify (silence is not ambiguity).
        plan.clear = bool(raw.get("clear", True))
        plan.question = one_line(raw.get("question"), MAX_QUESTION_CHARS)
        plan.assumption = one_line(raw.get("assumption"), MAX_ASSUMPTION_CHARS)
        plan.reason = one_line(raw.get("reason"), 200)
        if requested_fan_out and not plan.fan_out:
            guard = (
                "parallel fan-out rejected: ordered/dependent task topology"
                if plan.sequential or dependent
                else "parallel fan-out rejected: fewer than two usable subtasks"
            )
            plan.reason = f"{plan.reason}; {guard}".strip("; ")
        # A clarify with no question is not actionable, and one with no stated
        # fallback would be unsafe on silence — both degrade to "clear".
        if not plan.clear and not (plan.question and plan.assumption):
            plan.clear = True
            plan.question = plan.question or ""
    except Exception as e:  # noqa: BLE001 — never let plan shaping break a run
        _log.warning("plan shaping failed (%s); continuing without a plan", e)
        return Plan()
    return plan


# ------------------------------------------------------- first-step checking

def check_first_step(step: str, goal: str = "") -> tuple[bool, str]:
    """Sanity-check the FIRST step before committing to the rest of the plan.

    Research basis: 72.5% of long-horizon failures are process-level and error
    compounds super-exponentially, so an early bad sub-plan is the expensive
    one. This check is deterministic (free) — it rejects empty, consequential,
    no-op and off-goal first steps. Returns (ok, reason).
    """
    s = (step or "").strip()
    if not s:
        return False, "empty first step"
    kind = classify(s)
    if kind:
        return False, f"first step is a {kind} action, not research"
    if _NOOP_STEP.search(s):
        return False, "first step does no actual work"
    if len(s.split()) < 3:
        return False, "first step is too vague to execute"
    if goal:
        gw = {w for w in _words(goal) if len(w) > 3 and w not in _STOPWORDS}
        sw = {w for w in _words(s) if len(w) > 3 and w not in _STOPWORDS}
        if gw and not (gw & sw) and not _RESEARCH_VERB.search(s):
            return False, "first step does not connect to the goal"
    return True, ""


def check_step_result(result: str, goal: str = "",
                      min_chars: int = MIN_STEP_RESULT_CHARS) -> tuple[bool, str]:
    """Empirical gate on what step 1 ACTUALLY returned. Deterministic (free).

    If step 1 produced nothing usable, the remaining steps are built on sand —
    the caller must fall back rather than commit. Returns (ok, reason).
    """
    r = (result or "").strip()
    if not r:
        return False, "step 1 returned nothing"
    if len(r) < min_chars:
        return False, "step 1 returned too little to build on"
    if _NO_RESULT.search(r):
        return False, "step 1 reported it could not do the work"
    return True, ""


# ------------------------------------------------- dry run / state-the-action

@dataclass
class Action:
    """One consequential operation, described concretely enough to approve.

    ``kind`` is a consequence category ("send"/"spend"/"settings"/"share"/…),
    ``summary`` the verb phrase ("send an email"), ``target`` the thing acted
    on (recipient, file, account) and ``details`` the specifics the owner
    needs — amount, subject, which files, which URL. Values may be model- or
    content-derived; they are sanitized at render time.
    """

    kind: str
    summary: str
    target: str = ""
    details: dict = field(default_factory=dict)
    reversible: Optional[bool] = None

    def one_liner(self) -> str:
        """The single sentence the approval gate asks about."""
        head = one_line(self.summary, 120) or "take an action"
        tgt = one_line(self.target, 80)
        return f"About to {head}{f' → {tgt}' if tgt else ''}. Proceed?"


def preview_text(action: Action, header: str = "DRY RUN — nothing has happened yet") -> str:
    """Render the concrete "here is exactly what I will do" block.

    The owner approves a described action, never a vague one: which recipient,
    how much, which files. Long/structured values are flattened to one
    sanitized line each so a hostile value cannot forge extra structure or the
    gate's own yes/no framing.
    """
    try:
        lines = [f"🧾 {header}", f"  action:     {one_line(action.summary, 120) or '(unspecified)'}"]
        if action.kind:
            lines.append(f"  type:       {one_line(action.kind, 40)}")
        if action.target:
            lines.append(f"  target:     {one_line(action.target, 120)}")
        for k, v in list((action.details or {}).items())[:8]:
            key = one_line(k, 18).replace(":", "")
            if isinstance(v, (list, tuple)):
                shown = ", ".join(one_line(x, 60) for x in list(v)[:5])
                if len(v) > 5:
                    shown += f", …(+{len(v) - 5} more)"
            else:
                shown = one_line(v, 160)
            lines.append(f"  {key + ':':<11} {shown or '(empty)'}")
        if action.reversible is not None:
            lines.append(f"  reversible: {'yes' if action.reversible else 'NO'}")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — a preview must never break a gate
        _log.warning("preview render failed: %s", e)
        return f"🧾 {header}\n  action:     {one_line(getattr(action, 'summary', ''), 120)}"


async def confirm(approvals, chat_id: str, action: Action, notify,
                  timeout: float = 120.0, actor: str = "plugin") -> bool:
    """State the action concretely, THEN ask the existing approval gate.

    This is the plan/preview layer only — the yes/no decision, its audit trail
    and its fail-closed semantics stay entirely inside ``ymir.approval``,
    untouched. Fail-closed here too: if the preview could not be delivered the
    owner would be approving a sentence he never saw, so we return False
    WITHOUT asking. Missing pieces (no approvals, no chat) are also False.
    """
    if not (approvals and chat_id and notify and action):
        return False
    from ..events import Reply  # local import: keeps this module dependency-light

    try:
        await notify(chat_id, Reply(text=preview_text(action)))
    except Exception as e:  # noqa: BLE001
        _log.warning("preview delivery failed — refusing to ask blind: %s", e)
        return False
    try:
        return bool(await approvals.ask(chat_id, action.one_liner(), notify,
                                        timeout=timeout, actor=actor))
    except TypeError:
        # Older/narrower Approvals.ask signature — never let a signature drift
        # turn a fail-closed gate into an exception the caller might swallow.
        try:
            return bool(await approvals.ask(chat_id, action.one_liner(), notify))
        except Exception as e:  # noqa: BLE001
            _log.warning("approval failed (denying): %s", e)
            return False
    except Exception as e:  # noqa: BLE001
        _log.warning("approval failed (denying): %s", e)
        return False


# -------------------------------------------------------------- plan records
#
# So the owner can ask "what was your plan?" from iMessage. Deliberately an
# in-memory ring: plans are minutes-lived, and an in-memory buffer has no
# failure mode that could touch a run (no disk, no locks, no growth).

_RECORDS: list = []
_MAX_RECORDS = 20


def record(owner: str, goal: str, plan: Optional[Plan], mode: str,
           note: str = "") -> dict:
    """Remember the plan Ymir formed. Returns the (mutable) record so a caller
    can update ``mode`` once the run finishes. Never raises."""
    entry = {
        "ts": time.time(),
        "owner": owner or "",
        "goal": one_line(goal, 300),
        "mode": mode,
        "note": one_line(note, 200),
        "steps": list(plan.steps) if plan else [],
        "subtasks": [one_line(s.get("task", ""), 120) for s in plan.subtasks]
        if plan else [],
        "held": [(s, k) for s, k in plan.held] if plan else [],
        "question": plan.question if plan else "",
        "assumption": plan.assumption if plan else "",
        "answered": "",
    }
    try:
        _RECORDS.append(entry)
        if len(_RECORDS) > _MAX_RECORDS:
            del _RECORDS[: len(_RECORDS) - _MAX_RECORDS]
    except Exception:  # noqa: BLE001
        pass
    return entry


def recent(owner: str = "", limit: int = 1) -> list:
    """Most recent plan records, newest first. ``owner`` filters by chat."""
    try:
        rows = [r for r in _RECORDS if not owner or r.get("owner") == owner]
        return list(reversed(rows))[: max(1, limit)]
    except Exception:  # noqa: BLE001
        return []


def render(entry: dict) -> str:
    """Human-readable plan record for an iMessage reply."""
    if not isinstance(entry, dict):
        return "No plan on record."
    out = [f"🧭 Plan for: {entry.get('goal', '')}"]
    ago = max(0, int(time.time() - float(entry.get("ts") or 0)))
    out.append(f"mode: {entry.get('mode', '?')} · formed {ago}s ago")
    if entry.get("note"):
        out.append(f"note: {entry['note']}")
    steps = entry.get("steps") or []
    subs = entry.get("subtasks") or []
    if steps:
        out += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    elif subs:
        out += [f"• {s}" for s in subs]
    else:
        out.append("(no explicit steps — handled as one focused pass)")
    for s, k in entry.get("held") or []:
        out.append(f"⏸ held ({k} — needs your explicit OK): {s}")
    if entry.get("question"):
        out.append(f"❓ asked: {entry['question']}")
        if entry.get("answered"):
            out.append(f"↳ you said: {entry['answered']}")
        elif entry.get("assumption"):
            out.append(f"↳ no answer yet — assumed: {entry['assumption']}")
    return "\n".join(out)
