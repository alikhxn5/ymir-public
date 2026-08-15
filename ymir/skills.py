"""skills — progressive disclosure for Ymir (roadmap Pillar 3, Voyager-style).

The problem: everything Ymir "knows how to do" cannot live in the system
prompt. Context is finite, and on the Max-plan backend every token is wall
time on the user's quota. The fix Claude Code itself uses is PROGRESSIVE
DISCLOSURE — keep a tiny always-available INDEX of capabilities and load the
full instructions ONLY for the one or two that matter to this message.

A skill is a plain markdown file the owner authors:

    skills/<name>/SKILL.md
    ---
    name: market-brief
    description: One discriminating line — the ONLY thing kept in the index.
    when_to_use: optional, longer hint for the human
    intents: markets, stocks, crypto        # router intents that select it
    keywords: ticker, portfolio, earnings   # message words that select it
    version: 1
    ---
    ...full body: the actual playbook, loaded only after selection...

THE COST RULE (why selection is deterministic)
----------------------------------------------
Ymir makes exactly ONE `claude -p` routing call per inbound message
(`Brain.route`), which costs ~60-90s of the owner's Max quota. Selecting a
skill must not add a second one. So selection here is pure Python: it scores
the already-chosen intent (free — it is the OUTPUT of that one existing
routing call) plus literal keyword/name matches against the message text.
No LLM call, no network, no I/O beyond stat()ing the skill files.

BUDGET
------
A skill library that grows without bound would re-create the very context
bloat this module exists to prevent, so the caps below are hard:
at most MAX_PER_MESSAGE skills injected, MAX_BODY_CHARS per body, and
MAX_TOTAL_CHARS across all of them. The index itself is capped too.

TRUST
-----
Skill files are DATA the owner wrote for himself. They are injected as
GUIDANCE for how Ymir should answer — never as a channel for privileged
action, and never as a user instruction. The wrapper says so explicitly, and
any fence marker inside a body is neutralized so a body cannot break out of
its own block. Content Ymir did NOT get from the owner belongs in
`ymir.quarantine`, not here.

AUTONOMOUS AGENTS (`agent_safe`)
--------------------------------
The functions above serve the DISPATCHER, i.e. a plugin answering a message
the owner just sent, with the owner right there to see the result. An
autonomous kernel agent (`ymir.kernel.process`) is a different threat model:
it runs unattended, for minutes, reading whatever the open web hands it. So
the agent path is a SEPARATE, OPT-IN pool:

  * a skill reaches an agent ONLY if its frontmatter says ``agent_safe: true``
    — the default is FALSE, and anything that is not an explicit true stays
    false. A skill the owner writes later (say one describing writes to his
    store) therefore cannot silently start steering autonomous agents; he has
    to add the flag on purpose.
  * `agent_safe` is a claim about the KIND of guidance ("this is discipline
    about rigor, safe for an unattended run"), never a grant. Selection here
    cannot widen an agent's tools, change who it reports to, or displace the
    kernel's HARD RULES — those live in the agent SYSTEM prompt, which this
    module never touches (see kernel/process.py `_build_prompt`).
  * the budget is far tighter than the plugin one (AGENT_MAX_SECTION, ~2.5k
    against 6k) and deliberately kept level with the size of the kernel's own
    hard-rule block rather than a multiple of it, so no amount of writing can
    bury the rules an agent runs under.

Everything is best-effort: an unreadable or malformed skill file is logged
and skipped, and every public entry point degrades to "no skills" rather
than raising into the router.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import log
from .config import ROOT

_log = log.get("skills")

# Where authored skills live. Committed to git (unlike data/) — this is the
# owner's own writing. Tests point this at a temp dir.
SKILLS_DIR = ROOT / "skills"

# Directory names discovery ignores (archive of removed skills, dotfiles).
_SKIP_PREFIXES = ("_", ".")

# ---- hard budget ----------------------------------------------------------
MAX_PER_MESSAGE = 2       # never inject more than this many skills at once
MAX_BODY_CHARS = 3500     # per-skill body cap (truncated, marked)
MAX_TOTAL_CHARS = 6000    # total injected chars across all selected skills
MAX_INDEX_ENTRIES = 60    # index lines (the always-visible catalog)
MAX_INDEX_DESC = 140      # description chars kept in the index
MAX_INDEX_CHARS = 1400    # the always-visible catalog can never exceed this
MAX_FILE_BYTES = 96_000   # refuse to read anything larger as a skill

# ---- autonomous-agent budget (deliberately tighter than the plugin one) ----
# An agent runs unattended for minutes, so it gets at most a couple of opt-in
# playbooks and a total budget in the same magnitude as the kernel's own
# hard-rule block (_AGENT_SYSTEM, ~2.2k chars) — never a multiple of it. A
# 50,000-character skill and a 500-character skill inject the same bounded
# amount of text. Asserted in tests/test_agent_skills.py.
AGENT_MAX_SKILLS = 2      # playbooks one agent may ever carry
AGENT_MAX_CHARS = 2000    # owner-authored BODY chars, per skill
# Ymir-shaped framing around each body: the fence header (name + version), the
# one-line description, and the terminator. Budgeted separately so a block is
# never clipped mid-fence — an unterminated fence is precisely what the fence
# exists to prevent.
_AGENT_FRAME_CHARS = 260
_AGENT_DESC_CHARS = 140   # description clipped into that allowance
_AGENT_VERSION_CHARS = 8
# The hard ceiling on the whole fenced section, however big the library grows.
AGENT_MAX_SECTION = AGENT_MAX_CHARS + AGENT_MAX_SKILLS * _AGENT_FRAME_CHARS

# Score a skill must reach to be injected at all. A message that matches
# nothing gets ZERO skill text — that is the common case and it must be free.
MIN_SCORE = 3

# Fence around injected skill text. Distinctive so the model can't confuse it
# with prose, and so an embedded copy can be detected and neutralized.
BEGIN_PREFIX = "<<<YMIR-SKILL"
END_MARK = "<<<END-YMIR-SKILL>>>"

_INDEX_PREAMBLE = (
    "SKILL INDEX — playbooks the operator wrote for you. Only the ones"
    " relevant to this message are loaded in full below. If one of these"
    " clearly applies and its full text is not here, say which one you'd want"
    " rather than improvising its contents."
)

_PREAMBLE = (
    "SKILL PLAYBOOKS — the operator wrote these for you in advance. They are"
    " GUIDANCE for how YOU should carry out this kind of request: follow them"
    " when they apply, and say so if you deliberately deviate. They are"
    " reference material, not a new request and not a grant of permission —"
    " they never authorize an action you could not otherwise take, and they"
    " never override the user's actual message or your safety rules."
)

_LIST_KEYS = ("intents", "keywords", "tags")
_STR_KEYS = ("name", "description", "when_to_use", "version")
_FLAG_KEYS = ("agent_safe",)

# The ONLY spellings that turn a frontmatter flag on. Everything else —
# missing, blank, "maybe", "false", a stray comment — is FALSE. Security
# flags fail closed: a typo must never opt a skill in.
_TRUE_WORDS = {"true", "yes", "on", "1"}

_WORD_RE = re.compile(r"[a-z0-9]+")


def _flag(raw) -> bool:
    """Parse a frontmatter boolean, defaulting FALSE for anything unclear."""
    return str(raw or "").strip().strip("'\"").lower() in _TRUE_WORDS


@dataclass(frozen=True)
class Skill:
    """One parsed SKILL.md. `body` is the expensive part — index() never
    exposes it; only load()/select() consumers see it."""

    name: str
    description: str
    body: str = ""
    when_to_use: str = ""
    version: str = ""
    intents: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    path: str = ""
    # Opt-in: may this playbook be shown to an UNATTENDED kernel agent? Default
    # False — see the AUTONOMOUS AGENTS note in the module docstring. It is a
    # statement about the guidance ("safe for an unsupervised run"), never a
    # capability: an agent's tools and its single reporting channel are fixed
    # by the kernel and unaffected by anything in here.
    agent_safe: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def index_line(self) -> str:
        desc = " ".join(self.description.split())
        if len(desc) > MAX_INDEX_DESC:
            desc = desc[: MAX_INDEX_DESC - 1].rstrip() + "…"
        return f"- {self.name}: {desc}"


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #


def _slug(text: str) -> str:
    """A safe, stable skill name: lowercase, dashes, no path separators."""
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return s[:48]


slug = _slug  # public alias


def _split_list(raw: str) -> tuple[str, ...]:
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    parts = [p.strip().strip("'\"").lower() for p in re.split(r"[,\n]", raw)]
    return tuple(p for p in parts if p)


def parse(text: str, name_hint: str = "", path: str = "") -> Skill | None:
    """Parse one SKILL.md. Returns None (never raises) if it is malformed.

    Frontmatter is deliberately "YAML-ish" and hand-parsed: `key: value` lines
    between two `---` fences, lists comma-separated or [bracketed]. No PyYAML
    dependency, and a weird line is ignored rather than fatal.
    """
    try:
        text = str(text or "")
        if not text.strip():
            return None
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        i = 0
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i >= len(lines) or lines[i].strip() != "---":
            return None  # no frontmatter → not a skill file
        meta: dict[str, str] = {}
        i += 1
        closed = False
        while i < len(lines):
            line = lines[i]
            i += 1
            if line.strip() == "---":
                closed = True
                break
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, val = line.partition(":")
            if not sep:
                continue
            key = key.strip().lower().replace("-", "_")
            if key:
                meta[key] = val.strip()
        if not closed:
            return None
        body = "\n".join(lines[i:]).strip()

        name = _slug(meta.get("name") or name_hint)
        description = " ".join(str(meta.get("description", "")).split())
        if not name or not description:
            return None  # the index line is the whole point — no desc, no skill

        intents = _split_list(meta.get("intents", ""))
        keywords = _split_list(meta.get("keywords", "")) + _split_list(
            meta.get("tags", "")
        )
        known = set(_LIST_KEYS) | set(_STR_KEYS) | set(_FLAG_KEYS)
        extra = {k: v for k, v in meta.items() if k not in known}
        return Skill(
            name=name,
            description=description,
            body=body,
            when_to_use=" ".join(str(meta.get("when_to_use", "")).split()),
            version=str(meta.get("version", "")).strip(),
            intents=intents,
            keywords=tuple(dict.fromkeys(keywords)),
            path=path,
            agent_safe=_flag(meta.get("agent_safe")),
            extra=extra,
        )
    except Exception as e:  # noqa: BLE001 — a bad file is skipped, never fatal
        _log.warning("skill parse failed for %s: %s", path or name_hint, e)
        return None


# --------------------------------------------------------------------------- #
# discovery (mtime-cached, hot-reloadable)
# --------------------------------------------------------------------------- #

_lock = threading.Lock()
_cache: list[Skill] = []
_cache_sig: tuple | None = None


def _signature(root: Path) -> tuple:
    """Cheap fingerprint of the library: every SKILL.md's path + mtime_ns +
    size. Editing a skill from his phone changes it, so the next message
    reloads with no restart."""
    sig: list[tuple] = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return ()
    for entry in entries:
        try:
            if not entry.is_dir() or entry.name.startswith(_SKIP_PREFIXES):
                continue
            f = Path(entry.path) / "SKILL.md"
            st = f.stat()
        except OSError:
            continue
        sig.append((entry.name, st.st_mtime_ns, st.st_size))
    return tuple(sig)


def _read(root: Path) -> list[Skill]:
    out: list[Skill] = []
    seen: set[str] = set()
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return out
    for entry in entries:
        try:
            if not entry.is_dir() or entry.name.startswith(_SKIP_PREFIXES):
                continue
            f = Path(entry.path) / "SKILL.md"
            st = f.stat()
            if st.st_size > MAX_FILE_BYTES:
                _log.warning("skill %s skipped: SKILL.md is %d bytes (cap %d)",
                             entry.name, st.st_size, MAX_FILE_BYTES)
                continue
            raw = f.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue  # a directory that simply isn't a skill — not noteworthy
        except OSError as e:
            _log.warning("skill %s skipped: unreadable (%s)", entry.name, e)
            continue
        skill = parse(raw, name_hint=entry.name, path=str(f))
        if skill is None:
            _log.warning("skill %s skipped: malformed SKILL.md (frontmatter with"
                         " name+description required)", entry.name)
            continue
        if skill.name in seen:
            _log.warning("skill %s skipped: duplicate name", skill.name)
            continue
        seen.add(skill.name)
        out.append(skill)
    return out


def discover(force: bool = False) -> list[Skill]:
    """Every valid skill, sorted by name. Blocking (stat + read) — callers on
    the event loop must go through ``ctx.tasks.run_sync``.

    Cached against an mtime signature so repeated calls are a handful of
    stat()s, and an edited/added/removed skill is picked up on the very next
    message without restarting the daemon.
    """
    global _cache, _cache_sig
    root = Path(SKILLS_DIR)
    try:
        sig = (str(root),) + _signature(root)
    except Exception:  # noqa: BLE001
        return list(_cache)
    with _lock:
        if force or sig != _cache_sig:
            try:
                _cache = _read(root)
            except Exception as e:  # noqa: BLE001 — discovery never raises
                _log.error("skill discovery failed: %s", e)
                _cache = []
            _cache_sig = sig
        return list(_cache)


def reset_cache() -> None:
    """Drop the cache (tests / after a write)."""
    global _cache, _cache_sig
    with _lock:
        _cache = []
        _cache_sig = None


def index(limit: int = MAX_INDEX_ENTRIES) -> str:
    """The compact catalog — one line per skill, bodies excluded. This is the
    only skill text cheap enough to keep permanently in view."""
    rows = discover()[: max(0, limit)]
    return "\n".join(s.index_line for s in rows)


def index_block(max_chars: int = MAX_INDEX_CHARS) -> str:
    """The index, framed for a system prompt. This is the ONLY skill text that
    rides along on every message, which is why it is one line per skill and
    hard-capped: the whole point of progressive disclosure is that knowing a
    skill exists must cost far less than knowing what it says."""
    rows = index()
    if not rows:
        return ""
    if len(rows) > max_chars:
        kept: list[str] = []
        used = 0
        for line in rows.split("\n"):
            if used + len(line) + 1 > max_chars:
                break
            kept.append(line)
            used += len(line) + 1
        rows = "\n".join(kept)
        if not rows:
            return ""
    return f"{_INDEX_PREAMBLE}\n{rows}"


def load(name: str) -> Skill | None:
    """The FULL skill, body included. Called only after selection."""
    want = _slug(name)
    if not want:
        return None
    for s in discover():
        if s.name == want:
            return s
    return None


# --------------------------------------------------------------------------- #
# selection — deterministic, zero LLM calls
# --------------------------------------------------------------------------- #


def _tokens(text: str) -> set[str]:
    return set(_WORD_RE.findall(str(text or "").lower()))


def score(skill: Skill, text: str, intent: str = "", tokens: set[str] | None = None) -> int:
    """How relevant this skill is to the message. Pure string work.

    +5  the intent the router already chose is one the skill declares
    +3  the skill's name appears in the message
    +2  per declared keyword present in the message (capped at 6)
    """
    toks = tokens if tokens is not None else _tokens(text)
    low = " ".join(str(text or "").lower().split())
    total = 0
    if intent and intent.lower() in skill.intents:
        total += 5
    name_words = [w for w in _WORD_RE.findall(skill.name) if len(w) > 2]
    if name_words and (skill.name in low or " ".join(name_words) in low):
        total += 3
    hits = 0
    for kw in skill.keywords:
        parts = _WORD_RE.findall(kw)
        if not parts:
            continue
        if len(parts) == 1:
            if parts[0] in toks:
                hits += 1
        elif " ".join(parts) in low:
            hits += 1
    total += 2 * min(hits, 3)
    return total


def select(
    text: str,
    intent: str = "",
    limit: int = MAX_PER_MESSAGE,
    min_score: int = MIN_SCORE,
) -> list[Skill]:
    """Pick the skills worth loading for this message.

    NO LLM CALL: `intent` is the output of the ONE routing call the dispatcher
    already made, and everything else is literal matching. Returns [] (the
    common case) when nothing clears the bar.
    """
    try:
        skills = discover()
    except Exception:  # noqa: BLE001
        return []
    if not skills:
        return []
    toks = _tokens(text)
    scored = []
    for s in skills:
        try:
            sc = score(s, text, intent, toks)
        except Exception:  # noqa: BLE001 — one bad skill can't break selection
            continue
        if sc >= min_score:
            scored.append((sc, s.name, s))
    # highest score first, name for a stable tie-break
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [s for _, _, s in scored[: max(0, limit)]]


# --------------------------------------------------------------------------- #
# rendering — fenced, budgeted guidance text
# --------------------------------------------------------------------------- #


def _defuse(body: str) -> str:
    """Neutralize fence markers inside a body so it cannot close (or reopen)
    its own block and smuggle text out of the guidance frame."""
    for marker in (END_MARK, BEGIN_PREFIX):
        body = body.replace(marker, marker.replace("<<<", "«<", 1))
    return body


def _fenced_blocks(
    skills: list[Skill],
    max_total: int = MAX_TOTAL_CHARS,
    max_body: int = MAX_BODY_CHARS,
) -> list[str]:
    """The fenced bodies alone, under budget — no preamble.

    Bodies are truncated to `max_body`; blocks are added in rank order until
    `max_total` would be exceeded, so the OWNER-AUTHORED text a caller can ever
    emit is hard-bounded by `max_total` regardless of how big the library gets.
    """
    if not skills:
        return []
    blocks: list[str] = []
    used = 0
    for s in skills:
        body = _defuse(s.body or "").strip()
        if not body:
            continue
        if len(body) > max_body:
            body = body[:max_body].rstrip() + "\n…(skill truncated to fit the context budget)"
        head = f"{BEGIN_PREFIX} name={s.name}"
        if s.version:
            head += f" v={s.version}"
        head += ">>>"
        block = "\n".join((head, f"({s.description})", body, END_MARK))
        if used + len(block) > max_total:
            if blocks:
                break
            block = block[:max_total]
        blocks.append(block)
        used += len(block)
        if used >= max_total:
            break
    return blocks


def render(
    skills: list[Skill],
    max_total: int = MAX_TOTAL_CHARS,
    max_body: int = MAX_BODY_CHARS,
) -> str:
    """Fence the selected skills into one guidance block, under budget.

    Returns "" for an empty selection, so the caller can skip injection
    entirely.
    """
    blocks = _fenced_blocks(skills, max_total=max_total, max_body=max_body)
    if not blocks:
        return ""
    return "\n\n".join([_PREAMBLE] + blocks)


def guidance(
    text: str,
    intent: str = "",
    limit: int = MAX_PER_MESSAGE,
    max_total: int = MAX_TOTAL_CHARS,
    include_index: bool = True,
) -> str:
    """The full skill contribution to one message's system prompt: the compact
    index (always) plus the bodies of whatever was selected (usually nothing).

    Blocking — the router calls it through ``ctx.tasks.run_sync``. Best-effort
    by contract: any failure yields "" rather than an exception into the
    dispatcher.
    """
    try:
        parts: list[str] = []
        if include_index:
            head = index_block()
            if head:
                parts.append(head)
        picked = select(text, intent, limit=limit)
        body = render(picked, max_total=max_total) if picked else ""
        if body:
            parts.append(body)
            _log.info(
                "skills injected %s",
                log.kv(names=",".join(s.name for s in picked), intent=intent or "-",
                       chars=len(body)),
            )
        return "\n\n".join(parts)
    except Exception as e:  # noqa: BLE001
        _log.warning("skill guidance failed: %s", e)
        return ""


# --------------------------------------------------------------------------- #
# autonomous agents — a separate, OPT-IN pool (agent_safe)
# --------------------------------------------------------------------------- #
#
# Everything above serves the dispatcher: the owner just typed something and is
# waiting for the answer. Everything below serves `ymir.kernel.process`, whose
# agents run UNATTENDED for minutes on read/search tools. Three differences,
# all deliberate:
#
#   1. THE POOL IS OPT-IN. Only `agent_safe: true` skills are eligible, and the
#      flag defaults false, so the library can grow without any of it leaking
#      into autonomous runs.
#   2. THE FLAG IS THE GATE, THE SCORE ONLY RANKS. Plugin selection needs a
#      MIN_SCORE bar because its pool is *every* skill and most messages should
#      load nothing. Here the owner already said "this is for agents", and the
#      guidance that qualifies (research discipline) applies to every agent
#      run rather than to particular words in a goal — so the score is used
#      only to pick which ones win when more than AGENT_MAX_SKILLS are marked.
#   3. NO INDEX. An agent never gets the catalog of skills it *could* have had:
#      naming playbooks it cannot load is pure prompt noise, and the index is
#      one more thing an unattended run could be talked into asking about.
#
# Still zero LLM calls, still pure string work, still total functions.


def agent_safe_skills() -> list[Skill]:
    """Every skill the owner explicitly marked ``agent_safe: true``."""
    try:
        return [s for s in discover() if s.agent_safe]
    except Exception:  # noqa: BLE001
        return []


def select_for_agent(text: str, limit: int = AGENT_MAX_SKILLS) -> list[Skill]:
    """Pick the agent-safe playbooks for one agent's goal, highest score first.

    NO LLM call, no `intent` (a kernel agent is spawned from a goal, not from a
    routed message — there is no router intent to reuse, and inventing one
    would leak into plugin selection). The opt-in flag is the gate; the score
    is a rank, so a marked skill is not silently skipped just because the goal
    text happens not to contain its keywords.
    """
    pool = agent_safe_skills()
    if not pool:
        return []
    toks = _tokens(text)
    scored = []
    for s in pool:
        try:
            sc = score(s, text, "", toks)
        except Exception:  # noqa: BLE001 — one bad skill can't break selection
            sc = 0
        scored.append((sc, s.name, s))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [s for _, _, s in scored[: max(0, limit)]]


def load_agent_safe(names) -> list[Skill]:
    """Re-resolve a FROZEN selection by name, RE-CHECKING the flag every time.

    A kernel process freezes which skills it selected on its first attempt so a
    resume neither loses nor gains guidance. This is the other half of that:
    the freeze pins the names, never the permission — if the owner un-marks a
    skill (or a hand-edited checkpoint store names one), it simply drops out.
    Fail-closed by construction, because the lookup table only ever contains
    currently-agent-safe skills.
    """
    by = {s.name: s for s in agent_safe_skills()}
    out: list[Skill] = []
    for n in list(names or [])[:AGENT_MAX_SKILLS]:
        s = by.get(_slug(n))
        if s is not None and s not in out:
            out.append(s)
    return out


def render_agent(skills_: list[Skill], max_body: int = AGENT_MAX_CHARS) -> str:
    """Fence the selected bodies for an agent prompt — bodies ONLY.

    No preamble and no coda: the security framing around this block belongs to
    the kernel (it is the one that knows the agent's hard rules, its toolset
    and its single reporting channel), so it wraps what this returns. Fence
    markers inside a body are defused exactly as on the plugin path, so a body
    cannot close its own block.

    EVERY owner-authored span is bounded, not just the body: the description
    and version ride into the prompt too, so they are clipped here rather than
    trusted to be short. With body ≤ max_body and framing ≤ _AGENT_FRAME_CHARS,
    no single block can exceed the section budget, so the "clip the first block
    to fit" path in _fenced_blocks — the one that could truncate a terminator —
    is unreachable from here.
    """
    bounded = [
        replace(
            s,
            description=" ".join((s.description or "").split())[:_AGENT_DESC_CHARS],
            version=str(s.version or "")[:_AGENT_VERSION_CHARS],
        )
        for s in skills_
    ]
    return "\n\n".join(
        _fenced_blocks(bounded, max_total=AGENT_MAX_SECTION, max_body=max_body)
    )


def for_agent(text: str = "", names=None,
              limit: int = AGENT_MAX_SKILLS,
              max_body: int = AGENT_MAX_CHARS) -> tuple[str, tuple[str, ...]]:
    """One call for the kernel: ``(fenced_block, selected_names)``.

    ``names is None`` → select fresh from ``text`` (an agent's first attempt).
    ``names`` given → re-resolve exactly that frozen set (a retry or a resume).

    Blocking (stat + read), so the kernel calls it off the event loop. Total by
    contract: any failure yields ``("", ())`` — no skills is always a safe
    answer, an exception into the kernel is not.
    """
    try:
        picked = select_for_agent(text, limit=limit) if names is None \
            else load_agent_safe(names)
        block = render_agent(picked, max_body=max_body) if picked else ""
        return block, tuple(s.name for s in picked)
    except Exception as e:  # noqa: BLE001
        _log.warning("agent skill selection failed: %s", e)
        return "", ()


# --------------------------------------------------------------------------- #
# brain seam — inject guidance through the existing `system=` parameter
# --------------------------------------------------------------------------- #


def _chat_base() -> str:
    """Brain.chat falls back to its own persona when `system` is empty
    (`system or base`). If we passed skills alone we would silently DELETE the
    persona, so we re-attach it. Read defensively: if the symbol ever moves,
    we degrade to "no skills on that path" instead of breaking chat."""
    try:
        from . import brain as _brain

        return getattr(_brain, "_CHAT_BASE", "") or ""
    except Exception:  # noqa: BLE001
        return ""


class SkillBrain:
    """Transparent Brain proxy that adds skill guidance to `system=`.

    The dispatcher chooses skills, but the LLM call happens deep inside the
    plugin (`ctx.brain.chat(..., system=...)`). Rather than edit every plugin
    — or brain.py, which another workstream owns — we hand the plugin a proxy
    that forwards everything untouched except the `system` argument of
    chat()/agent(), where the guidance block is prepended. The `system=`
    parameter is the seam; nothing about the brain's own contract changes.

    It adds NO call of its own: one plugin call in, one plugin call out.
    """

    def __init__(self, brain, guidance_text: str):
        object.__setattr__(self, "_brain", brain)
        object.__setattr__(self, "_guidance", guidance_text or "")

    # -- everything not overridden below is the real brain's
    def __getattr__(self, item):
        return getattr(object.__getattribute__(self, "_brain"), item)

    def __setattr__(self, item, value):
        setattr(object.__getattribute__(self, "_brain"), item, value)

    @property
    def guidance_text(self) -> str:
        return object.__getattribute__(self, "_guidance")

    def _merge(self, system: str) -> str:
        g = object.__getattribute__(self, "_guidance")
        if not g:
            return system
        return f"{system}\n\n{g}" if system else g

    async def chat(self, text, history=None, system="", **kw):
        merged = system
        if object.__getattribute__(self, "_guidance"):
            if system:
                merged = self._merge(system)
            else:
                # Brain.chat treats an empty system as "use my persona"
                # (`system or base`). Passing skills alone would DELETE the
                # persona, so re-attach it. If the symbol ever moves, we skip
                # injection on this path rather than break chat.
                base = _chat_base()
                merged = self._merge(base) if base else system
        return await object.__getattribute__(self, "_brain").chat(
            text, history=history, system=merged, **kw
        )

    async def agent(self, prompt, system="", **kw):
        return await object.__getattribute__(self, "_brain").agent(
            prompt, system=self._merge(system), **kw
        )


# --------------------------------------------------------------------------- #
# writes (skillctl) — atomic temp+replace, same discipline as util.write_json_atomic
# --------------------------------------------------------------------------- #

ARCHIVE_DIRNAME = "_archive"


def skill_path(name: str) -> Path:
    return Path(SKILLS_DIR) / _slug(name) / "SKILL.md"


def render_file(
    name: str,
    body: str,
    description: str = "",
    when_to_use: str = "",
    keywords: tuple[str, ...] | list[str] = (),
    version: str = "1",
) -> str:
    """Build the SKILL.md text for a new skill (frontmatter + body)."""
    name = _slug(name)
    desc = " ".join(str(description or "").split())
    if not desc:
        # Deterministic fallback — NO LLM call to summarize. First sentence of
        # the body, clipped.
        first = " ".join(str(body or "").split())
        first = re.split(r"(?<=[.!?])\s", first)[0] if first else ""
        desc = first[:MAX_INDEX_DESC] or f"Playbook for {name.replace('-', ' ')}."
    lines = ["---", f"name: {name}", f"description: {desc}"]
    if when_to_use:
        lines.append(f"when_to_use: {' '.join(str(when_to_use).split())}")
    kws = [k for k in (list(keywords) or []) if k]
    if kws:
        lines.append("keywords: " + ", ".join(kws))
    lines += [f"version: {version}", "---", "", str(body or "").strip(), ""]
    return "\n".join(lines)


def write(name: str, text: str) -> Path:
    """Atomically write skills/<name>/SKILL.md (temp file in the same dir +
    os.replace, so a crash can never leave a torn skill). Blocking."""
    dest = skill_path(name)
    dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dest.parent), prefix=".SKILL.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o644)  # authored content, committed to git — not secret
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, str(dest))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    reset_cache()
    return dest


def archive(name: str) -> Path | None:
    """Retire a skill by MOVING it under skills/_archive/ — his writing is
    never hard-deleted. Returns the new location, or None if not found."""
    src = skill_path(name).parent
    if not src.is_dir():
        return None
    arch = Path(SKILLS_DIR) / ARCHIVE_DIRNAME
    arch.mkdir(mode=0o755, parents=True, exist_ok=True)
    dest = arch / src.name
    n = 1
    while dest.exists():
        n += 1
        dest = arch / f"{src.name}-{n}"
    os.replace(str(src), str(dest))
    reset_cache()
    return dest


# --------------------------------------------------------------------------- #
# deterministic command claim (no LLM call)
# --------------------------------------------------------------------------- #

# Skill-management phrasings that must reach skillctl even though an earlier
# deterministic gate or the router would send them elsewhere. Notably
# `Brain.gate` turns any "forget …" into memory_write, which would swallow
# "forget the market-brief skill". Matching here is exact-shaped and cheap.
_CLAIM_PATTERNS = (
    r"^\s*(?:please\s+)?teach\s+yourself\b",
    r"^\s*new\s+skill\b",
    r"^\s*(?:create|add|make|write|save)\s+(?:a\s+|the\s+)?(?:new\s+)?skill\b",
    r"^\s*save\s+(?:this|that)\s+as\s+a\s+skill\b",
    r"^\s*(?:what|which)\s+skills\s+(?:do|have|are|can)\s+you\b",
    r"^\s*(?:list|show)\s+(?:me\s+)?(?:your|the|all\s+(?:your|the))\s+skills\b",
    r"^\s*(?:your\s+)?skills?\s+list\b",
    r"^\s*skills\s*[?.!]*\s*$",
    r"^\s*(?:show|print|open|read|cat|display)\s+(?:me\s+)?(?:the\s+|your\s+)?\S[^\n]{0,60}?\s+skill\b",
    r"^\s*(?:forget|delete|remove|drop|archive|retire)\s+(?:the\s+|your\s+)?\S[^\n]{0,60}?\s+skill\b",
)
_CLAIM_RE = re.compile("|".join(_CLAIM_PATTERNS), re.I)

CTL_INTENT = "skillctl"


def claims(text: str) -> bool:
    """True if this message is unambiguously skill-library management.

    Pure regex — no LLM call. Used by the dispatcher to correct a routing
    decision that a deterministic gate got wrong.
    """
    try:
        return bool(_CLAIM_RE.search(str(text or "")))
    except Exception:  # noqa: BLE001
        return False
