"""Capability manifest — what a brain tool loop is allowed to touch.

WHY THIS EXISTS
---------------
Before this module, the lethal-trifecta invariant (private data + untrusted
content + an outbound channel must never meet in one tool loop) lived in a
COMMENT in `brain.agent` and in whatever each of the 47 plugins remembered to
pass in `tools=[...]`. Finding F-4 in `docs/blue-team.md` is what that costs:
`assignment_helper` passed `Read` + `WebFetch` together, `brain.agent` dutifully
selected the weaker deny list, and nothing structural objected. A repo-wide AST
scan now catches that *shape* (`tests/test_tool_lock.py`), but a lint is not an
enforcement — it only sees literal lists in plugin source.

So: every plugin DECLARES which capabilities it may hold, the declaration lives
in ONE reviewable table (below), and `brain` intersects every requested tool
list against the caller's declaration at the single call boundary. A plugin
that never declared `network` cannot obtain `WebFetch` even if it asks for it.

WHAT THIS IS NOT
----------------
This is **not** an in-process sandbox and it does not pretend to be one. Any
code running inside the daemon can call `asyncio.create_subprocess_exec` itself
(`device.py`, `devjob.py`, `webdev.py` legitimately do, with their own explicit
permission flags). A hostile `.py` dropped into `ymir/plugins/` owns the process
at import time; `ymir/integrity.py` is the control for that, not this module.

What this DOES buy, precisely:
  * capability drift in the plugin layer becomes structurally impossible
    instead of review-dependent (the F-4 class of bug);
  * the grant is centrally auditable — one table, not 27 call sites;
  * the narrowing composes with, and never replaces, the existing deny lists
    (`_EXEC_DENY`/`_AGENT_DENY`/`_JUDGE_DENY`) and `--permission-mode manual`.

DIRECTION OF ENFORCEMENT
------------------------
`narrow()` only ever REMOVES tools. There is no code path in which a manifest
entry adds a tool a caller did not ask for, so a bad manifest edit can break a
feature but can never widen a permission.

THE DEFAULT FOR AN UNDECLARED PLUGIN
------------------------------------
`DEFAULT_PROFILE` = {private-data, search} — exactly the tool set
`brain.agent` already hands a caller that passes `tools=None`
(`Read/Glob/Grep/WebSearch`). It is the historical FLOOR, not a target:
  * it contains no PRIVILEGED capability (no `network`, no `mail`,
    no `mail-write`, never `exec`), so forgetting to declare can never obtain
    an outbound channel or a third-party mailbox;
  * it cannot widen anything that exists today, so adding the manifest to a
    live tree of 47 plugins is behaviour-preserving where it must be;
  * `private-data` inside it is separately confined by `read_confinement()`
    below — the reads it permits no longer include `~/.ssh`, the Keychain,
    `chat.db` or Ymir's own `config.json`.
The migration path is explicit: to hold a privileged capability a plugin must
appear in `MANIFEST` with it. To hold LESS than the floor, declare that too —
several plugins below declare `()`.

PRINCIPALS RESOLVE PER MODULE; SIBLING IMPORTS RUN AS THE CALLER
----------------------------------------------------------------
A principal is the module basename of the plugin CLASS (`plugins/base.py`
binds it around every coroutine the class defines). Helper code imported from
a sibling plugin module does NOT carry that sibling's entry: it executes under
the CALLER's principal, because the ContextVar bound around the calling
plugin's coroutine outranks the stack walk. A brain call added to a shared
helper in a reply-channel-only module therefore runs with whatever powers the
importing plugin holds, not with the helper's own row in this table, which is
why `tests/test_tool_lock.py` pins those modules to zero brain call sites.
"""

from __future__ import annotations

import contextvars
import os
import sys
from dataclasses import dataclass, field

from . import log

_log = log.get("capabilities")

# --------------------------------------------------------------------------- #
# the vocabulary
# --------------------------------------------------------------------------- #

#: Native local file reads — `Read`/`Glob`/`Grep`. The "private data" leg.
PRIVATE_DATA = "private-data"
#: Curated web search (`WebSearch`). Untrusted CONTENT enters, but the model
#: never chooses a URL, so there is no reliable outbound channel here.
SEARCH = "search"
#: Model-chosen outbound GET (`WebFetch`). Both an ingestion path for untrusted
#: content AND an exfiltration channel — the leg that makes the trifecta lethal.
NETWORK = "network"
#: Third-party mailbox/calendar READS over MCP (Gmail, Google Calendar).
#: Private data that lives off-box.
MAIL = "mail"
#: Third-party mailbox/calendar WRITES over MCP (create draft/event, …).
MAIL_WRITE = "mail-write"
#: Declarative only — see REPLY_CHANNEL note below.
REPLY_CHANNEL = "reply-channel"
#: Shell / file writes / subagents. Present in the vocabulary so the table can
#: state the invariant; NO profile may hold it and `narrow()` strips it
#: unconditionally. `_EXEC_DENY` remains the actual lock.
EXEC = "exec"

CAPABILITIES = frozenset(
    {PRIVATE_DATA, SEARCH, NETWORK, MAIL, MAIL_WRITE, REPLY_CHANNEL, EXEC}
)

#: Capabilities that require an explicit manifest entry. The undeclared default
#: holds none of them.
PRIVILEGED = frozenset({NETWORK, MAIL, MAIL_WRITE})

# REPLY_CHANNEL is honest bookkeeping, not a tool gate: a plugin's reply reaches
# the owner by RETURNING a `Reply`, which never passes through the tool loop, so
# `narrow()` has nothing to intersect it against. It is recorded because the
# trifecta rule below is only sound while the reply leg is universal — every
# plugin has it. Where a plugin can emit to a THIRD party (Shopify mutations,
# Instagram posts, Gmail drafts) that path is gated by `ymir/approval.py` and
# the audit log, not here. Do not read a REPLY_CHANNEL declaration as a control.

# --------------------------------------------------------------------------- #
# tool → capability
# --------------------------------------------------------------------------- #

_TOOL_CAP: dict[str, str] = {
    # local reads
    "Read": PRIVATE_DATA,
    "Glob": PRIVATE_DATA,
    "Grep": PRIVATE_DATA,
    "NotebookRead": PRIVATE_DATA,
    "LS": PRIVATE_DATA,
    # curated search
    "WebSearch": SEARCH,
    # model-chosen outbound
    "WebFetch": NETWORK,
    # exec/write family — never grantable through the brain
    "Bash": EXEC,
    "BashOutput": EXEC,
    "KillShell": EXEC,
    "Write": EXEC,
    "Edit": EXEC,
    "MultiEdit": EXEC,
    "NotebookEdit": EXEC,
    "Task": EXEC,
}

#: MCP namespaces Ymir actually uses (inbox.py). Anything else under `mcp__`
#: is unknown and therefore stripped.
_MCP_MAIL_PREFIXES = (
    "mcp__claude_ai_Gmail__",
    "mcp__claude_ai_Google_Calendar__",
)
#: Read-only verbs inside those namespaces. Everything else in them is treated
#: as a WRITE — an unrecognized verb must not fall into the weaker bucket.
_MCP_READ_VERBS = frozenset({
    "search_threads", "get_thread", "get_message", "list_labels", "list_drafts",
    "list_calendars", "list_events", "get_event", "search_events",
    "suggest_time",
})

#: Sentinel for a tool name we do not recognize. No profile grants it, so it is
#: stripped — the fail-closed direction. A new tool must be classified here.
UNKNOWN = "unknown"


def tool_capability(tool: str) -> str:
    """Which capability a tool name belongs to. Never raises."""
    name = str(tool or "").strip()
    if not name:
        return UNKNOWN
    # A scoped rule ("Read(//x/**)", "WebFetch(domain:a.com)") classifies as its
    # base tool: scoping narrows a grant, it never changes which leg it is.
    base = name.split("(", 1)[0].strip()
    if base in _TOOL_CAP:
        return _TOOL_CAP[base]
    for prefix in _MCP_MAIL_PREFIXES:
        if base.startswith(prefix):
            verb = base[len(prefix):]
            return MAIL if verb in _MCP_READ_VERBS else MAIL_WRITE
    return UNKNOWN


# --------------------------------------------------------------------------- #
# the manifest
# --------------------------------------------------------------------------- #

#: Keyed by plugin MODULE basename (`ymir/plugins/<name>.py`). Every plugin that
#: calls the brain is listed; a plugin that never calls it declares `()` so the
#: table states the whole tree rather than a subset. Adding a capability here is
#: the ONLY way to obtain a privileged one.
MANIFEST: dict[str, tuple[str, ...]] = {
    # -- trusted web briefs -------------------------------------------------
    # Model-chosen outbound fetch, and therefore NO local reads and no mailbox:
    # the trifecta rule below would strip `network` from any entry that tried to
    # hold both. These are the plugins commit 666179f deliberately left holding
    # WebFetch, and `brain.agent` already withholds private facts from them.
    "markets": (NETWORK, SEARCH, REPLY_CHANNEL),
    "worldbrief": (NETWORK, SEARCH, REPLY_CHANNEL),
    # SEARCH without NETWORK: parts of this brief's prompt are guest-editable
    # from the chatbox, so the agent-chosen outbound GET (WebFetch) is given
    # up here exactly as the kernel agents gave it up. Dropping NETWORK is
    # also what makes plan_call emit the structural bare WebFetch deny.
    "kinbrief": (SEARCH, REPLY_CHANNEL),
    # Same posture, for the general per-guest brief: the prompt is assembled
    # from text a guest typed, so no NETWORK (no agent-chosen WebFetch), and
    # no PRIVATE_DATA. It has no REPLY_CHANNEL either, because a guest brief
    # is returned into the chatbox and must never acquire a way to message
    # anyone.
    "guestbrief": (SEARCH,),
    "career": (NETWORK, SEARCH, REPLY_CHANNEL),
    "igrowth": (NETWORK, SEARCH, REPLY_CHANNEL),
    "marketing": (NETWORK, SEARCH, REPLY_CHANNEL),
    "appfactory": (NETWORK, SEARCH, REPLY_CHANNEL),
    # assignment_helper ingests instructor-authored Canvas text — the F-4 site.
    # It keeps research tools and is structurally barred from local reads.
    "assignment_helper": (NETWORK, SEARCH, REPLY_CHANNEL),
    # -- local-read plugins -------------------------------------------------
    "chat": (PRIVATE_DATA, SEARCH, REPLY_CHANNEL),
    "icloud": (PRIVATE_DATA, REPLY_CHANNEL),
    "finance": (PRIVATE_DATA, REPLY_CHANNEL),
    "studio": (PRIVATE_DATA, SEARCH, REPLY_CHANNEL),
    "nightshift": (PRIVATE_DATA, SEARCH, REPLY_CHANNEL),
    # -- third-party mailbox (MCP) -----------------------------------------
    # Gmail/Calendar reads plus the single approval-gated write tools. No
    # `network`: a loop holding the mailbox must not also hold a fetch channel.
    "inbox": (MAIL, MAIL_WRITE, REPLY_CHANNEL),
    # -- research / prose only ---------------------------------------------
    "chiefofstaff": (SEARCH, REPLY_CHANNEL),
    "ecom_pro": (SEARCH, REPLY_CHANNEL),
    "garage": (SEARCH, REPLY_CHANNEL),
    "morningbrief": (SEARCH, REPLY_CHANNEL),
    "webdev": (SEARCH, REPLY_CHANNEL),
    "weeklypost": (SEARCH, REPLY_CHANNEL),
    # `facts` builds its prompt from RAW recent conversation and only distills
    # text — it asked for `tools=[]` and now cannot be handed anything at all.
    "facts": (REPLY_CHANNEL,),
    # `lifeplan` is the same posture: its whole prompt is the owner's own plan
    # file plus the wall clock, and it only restates that back. No search, no
    # fetch, nothing to hand the loop.
    "lifeplan": (REPLY_CHANNEL,),
    # `almanac` is calendar math plus a seeded Belmont academic calendar. Its
    # page fetch is a direct stdlib GET at a hardcoded belmont.edu URL (the
    # canvas/deadline_watch precedent, never a model-chosen fetch), and its
    # one brain.chat re-parse embeds the fetched page quarantined as data
    # with no tools. Reply channel only.
    "almanac": (REPLY_CHANNEL,),
    # `rollups` is the same posture as `facts`: its daily digest embeds RAW
    # recent conversation and the weekly/monthly ones embed prior digests —
    # every call is `tools=[]`, so nothing can be handed to the loop.
    "rollups": (REPLY_CHANNEL,),
    # `architect` runs ONE tool-free reasoning call (`brain.deliberate`, the
    # `judge()` lock: _JUDGE_DENY + manual mode) over text it was handed. It
    # reads nothing, fetches nothing, and returns a brief — so the reply
    # channel is the whole of it, and the manifest says so out loud.
    "architect": (REPLY_CHANNEL,),
    # -- agent delegation ---------------------------------------------------
    # These two never call the brain themselves, but they SPAWN autonomous
    # kernel agents (`agentctl` via `ctx.kernel.spawn`, `orchestrate` via
    # `Orchestrator`), and the agent task inherits the spawning plugin's
    # principal. Capability delegation requires the delegator to hold what it
    # delegates, so both carry the kernel's read/research posture — SAFE_TOOLS,
    # nothing more. A plugin that starts spawning agents without declaring this
    # finds its agents toolless, which is the fail-closed direction.
    "agentctl": (PRIVATE_DATA, SEARCH, REPLY_CHANNEL),
    "orchestrate": (PRIVATE_DATA, SEARCH, REPLY_CHANNEL),
    # -- plugins that never call the brain ---------------------------------
    # Declared empty on purpose: if one of them grows a brain call it starts
    # with nothing and must be added here deliberately.
    "backtest": (REPLY_CHANNEL,),
    "beatedit": (REPLY_CHANNEL,),
    # billys reads the Clover POS over HTTPS with a merchant token and does
    # arithmetic on the result. No brain call, so the reply channel is all it
    # gets. The token is read from config and never reaches a prompt.
    "billys": (REPLY_CHANNEL,),
    "biz": (REPLY_CHANNEL,),
    # manual review ledger + pure-python weekly stats; no brain, no network
    # until the Google Business Profile tier is configured.
    "bizreviews": (REPLY_CHANNEL,),
    "canvas": (REPLY_CHANNEL,),
    "clubroom": (REPLY_CHANNEL,),
    "commerce": (REPLY_CHANNEL,),
    # congress pulls official House Clerk disclosures with stdlib urllib and
    # parses them locally. No brain call anywhere in the module, so the reply
    # channel is all it holds (same posture as billys).
    "congress": (REPLY_CHANNEL,),
    "convert": (REPLY_CHANNEL,),
    # dealership does arithmetic over an Excel workbook with openpyxl and
    # stdlib — no brain call anywhere in the module, so the reply channel is
    # the whole of it. `private-data` would be exactly wrong here even though
    # it reads a file: the read is a direct openpyxl call at a path the OWNER
    # configured, never a path handed to a model, and this is the one plugin
    # a NON-OWNER (a business guest) can reach. A read tool inside it would be
    # a read tool one prompt away from the guest surface.
    "deadline_watch": (REPLY_CHANNEL,),
    "dealership": (REPLY_CHANNEL,),
    # device/devjob/remote build their OWN `claude` invocations with their own
    # explicit permission flags — outside this boundary by construction (see
    # docs/blue-team.md). Nothing they do reaches `brain._cc`.
    "device": (REPLY_CHANNEL,),
    "devjob": (REPLY_CHANNEL,),
    "gates": (REPLY_CHANNEL,),
    "instagram": (REPLY_CHANNEL,),
    # guests_admin is the OWNER's read-only view of the guest chatbox's own
    # files (transcripts, consent, usage). Pure stdlib reads outside any tool
    # loop, zero brain calls — so it holds the reply channel and nothing else.
    # `private-data` would be wrong here as well as unnecessary: it never hands
    # a path to a model, and a plugin that reads guest conversations must not
    # be the one holding a read tool a prompt could aim somewhere else.
    "guests_admin": (REPLY_CHANNEL,),
    # insiders fetches SEC EDGAR with stdlib urllib outside any tool loop and
    # never calls the brain (quota rule for scheduled jobs) — same shape as
    # watchlist/soundcloud_watch, so reply channel only.
    "insiders": (REPLY_CHANNEL,),
    # knowledge searches its own SQLite index over the local corpus dir —
    # stdlib file IO outside any tool loop, zero brain calls, zero network.
    "knowledge": (REPLY_CHANNEL,),
    "learn": (REPLY_CHANNEL,),
    "ledger": (REPLY_CHANNEL,),
    "life": (REPLY_CHANNEL,),
    "litreview": (REPLY_CHANNEL,),
    # localroute reads ONE local file (data/route_shadow.jsonl) and asks the
    # local Ollama server whether it is up. No brain call, no model-chosen
    # fetch — the loopback health GET is not a `WebFetch` and never enters a
    # tool loop, so there is nothing here for `narrow()` to intersect.
    "localroute": (REPLY_CHANNEL,),
    "measure": (REPLY_CHANNEL,),
    # meds keeps its schedule/streak state in DATA/ and nudges over iMessage —
    # "No brain calls, no network — pure stdlib" (its own module docstring).
    "meds": (REPLY_CHANNEL,),
    "meta": (REPLY_CHANNEL,),
    "mlsignals": (REPLY_CHANNEL,),
    "movie": (REPLY_CHANNEL,),
    "music": (REPLY_CHANNEL,),
    "proactive": (REPLY_CHANNEL,),
    "rip": (REPLY_CHANNEL,),
    "selfmonitor": (REPLY_CHANNEL,),
    # selfupdate shells out to git and to scripts/selfupdate.sh directly; it
    # never calls the brain, and its one consequential step is gated by the
    # approval path, not by a tool grant.
    "selfupdate": (REPLY_CHANNEL,),
    "shopify": (REPLY_CHANNEL,),
    "skillctl": (REPLY_CHANNEL,),
    "soundcloud_watch": (REPLY_CHANNEL,),
    # valuewatch fetches Yahoo/FRED itself (curl_cffi/_pricecache) and never
    # calls the brain, so it needs no model-facing tool grant.
    "valuewatch": (REPLY_CHANNEL,),
    "watchlist": (REPLY_CHANNEL,),
    # wsbbuzz counts ticker mentions in cached Reddit pulls with stdlib
    # urllib + regex — no brain call anywhere, so the nightly digest's reply
    # channel is the whole of it.
    "wsbbuzz": (REPLY_CHANNEL,),
}

#: Autonomous kernel agents. `kernel/process.py` fixes `SAFE_TOOLS` in code and
#: `tests/test_tool_lock.py` pins it; this entry is the same statement in the
#: manifest's own language, so a kernel path that ever grew a `tools=` argument
#: is covered too.
KERNEL_PRINCIPAL = "kernel"
MANIFEST[KERNEL_PRINCIPAL] = (PRIVATE_DATA, SEARCH, REPLY_CHANNEL)

#: Non-owner (guest) traffic — `Brain.guest_chat`, driven by whoever holds an
#: invite link. It holds NOTHING: an untrusted principal must not fall through
#: to `CORE`, which is the widest profile in the system and the one branch of
#: `plan_call` that emits no bare capability denies. With this entry the guest
#: call gets `Read/Glob/Grep/NotebookRead/WebSearch/WebFetch/mcp__*` denied
#: structurally, on top of `_JUDGE_DENY` + `--permission-mode manual`.
GUEST_PRINCIPAL = "guest"
MANIFEST[GUEST_PRINCIPAL] = ()

#: A guest the owner has explicitly marked `tier: "trusted"` in config.json —
#: `Brain.trusted_guest_chat`. Holds SEARCH and nothing else: WebSearch browses
#: curated results without an agent-chosen URL, so the exfil leg stays closed.
#: Deliberately NOT `network`: `plan_call` emits its bare WebFetch deny only
#: when `network` is absent, so declaring it would strip a structural deny.
#: The name is reserved — no plugin module may ever be named trusted_guest.py,
#: or it would silently inherit this profile (MANIFEST keys double as plugin
#: module basenames).
TRUSTED_GUEST_PRINCIPAL = "trusted_guest"
MANIFEST[TRUSTED_GUEST_PRINCIPAL] = (SEARCH,)

#: What an undeclared plugin gets. See the module docstring for why this is the
#: floor rather than the empty set.
DEFAULT_PROFILE = frozenset({PRIVATE_DATA, SEARCH, REPLY_CHANNEL})

#: Resolution result meaning "this call did not originate in the plugin layer".
#: Core modules (`brain`, `humanizer`, `router`, the kernel's own wiring) and
#: direct callers (tests, a REPL) are the enforcement layer itself; gating them
#: against themselves would be theatre — anyone able to call `Brain.agent()`
#: with arbitrary kwargs can equally call `Brain._cc` or spawn `claude` outright.
#: Documented as a boundary, not hidden: docs/blue-team.md says so plainly.
CORE = "<core>"


def _sanitize(caps) -> frozenset[str]:
    """Reduce a declaration to what may actually be held.

    Two invariants, both fail-closed:
      * `exec` is never held (the deny lists own that leg), and an unknown
        capability name is dropped rather than ignored;
      * THE TRIFECTA RULE — a principal may not hold `network` together with a
        private-data leg (`private-data` or `mail`). When a declaration asks for
        both, `network` is the leg that goes: dropping the model-chosen outbound
        GET removes the exfiltration path while leaving the plugin able to read
        and to browse via WebSearch. This is the check that makes F-4
        unrepresentable rather than merely un-greppable.
    """
    try:
        out = {c for c in (caps or ()) if c in CAPABILITIES and c != EXEC}
    except TypeError:  # not iterable — treat a malformed entry as no grant
        return frozenset()
    if NETWORK in out and (PRIVATE_DATA in out or MAIL in out):
        _log.error(
            "manifest entry holds network together with a private-data leg —"
            " dropping network %s",
            log.kv(caps=",".join(sorted(out))),
        )
        out.discard(NETWORK)
    return frozenset(out)


def profile(principal: str, declared=None) -> frozenset[str]:
    """The capability set a principal actually holds.

    `declared` is the plugin's own optional `capabilities` class attribute. It
    can only ever NARROW the manifest entry (intersection): a plugin may hold
    itself to less than the table allows, and can never grant itself more —
    which is why the table is the authority and the attribute is a courtesy.
    """
    if principal == CORE:
        return CAPABILITIES - {EXEC}
    caps = _sanitize(MANIFEST.get(principal, DEFAULT_PROFILE))
    if declared is not None:
        caps &= _sanitize(declared)
    return caps


# --------------------------------------------------------------------------- #
# principal resolution
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Principal:
    name: str
    declared: tuple[str, ...] | None = None


_current: contextvars.ContextVar = contextvars.ContextVar("ymir_principal", default=None)

#: Frames that are pass-through plumbing rather than a caller: the brain itself,
#: this module, and the SkillBrain proxy (`ymir/skills.py` forwards `**kw` and
#: rewrites only `system=`, so the plugin behind it is the real principal).
_TRANSPARENT = (
    "ymir.brain",
    "ymir.capabilities",
    "ymir.skills",
    "ymir.plugins.base",
)

_MAX_FRAMES = 60


class _Scope:
    """Context manager returned by `principal_scope`. Best-effort by design:
    if the ContextVar machinery ever raises, the scope degrades to a no-op
    rather than failing a plugin invocation."""

    __slots__ = ("_token",)

    def __init__(self, token):
        self._token = token

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._token is not None:
            try:
                _current.reset(self._token)
            except Exception:  # noqa: BLE001
                pass
        return False


def principal_scope(name: str, declared=None) -> _Scope:
    """Bind the current principal for the dynamic extent of a plugin call.

    Installed automatically by `Plugin.__init_subclass__` around every coroutine
    a plugin class defines, which is what makes attribution survive the two
    things a frame walk cannot follow: `asyncio.create_task` and
    `asyncio.wait_for`. A Task copies the ambient context at creation time, so a
    brain call the plugin spawns into the background is still attributed to it.
    """
    try:
        token = _current.set(
            Principal(str(name or ""), tuple(declared) if declared is not None else None)
        )
    except Exception:  # noqa: BLE001
        token = None
    return _Scope(token)


def _frame_principal() -> str:
    """Nearest plugin/kernel module on the Python stack, or "" if there is none.

    The fallback for module-level plugin functions (`inbox._triage`,
    `worldbrief._brief`) that are called outside a wrapped plugin method, and
    for scheduler jobs registered as plain closures.
    """
    try:
        frame = sys._getframe(1)
    except Exception:  # noqa: BLE001
        return ""
    depth = 0
    while frame is not None and depth < _MAX_FRAMES:
        mod = frame.f_globals.get("__name__") or ""
        if mod not in _TRANSPARENT:
            if mod.startswith("ymir.plugins."):
                return mod.rsplit(".", 1)[-1]
            if mod.startswith("ymir.kernel"):
                return KERNEL_PRINCIPAL
        frame = frame.f_back
        depth += 1
    return ""


def current_principal() -> Principal:
    """Who this brain call is being made on behalf of.

    ContextVar first (survives task boundaries), stack walk second (survives a
    missing scope), `CORE` last. `CORE` means "not the plugin layer" — see the
    constant's docstring for why that is pass-through and not a silent hole.
    """
    try:
        bound = _current.get()
        if bound is not None and bound.name:
            return bound
        found = _frame_principal()
        if found:
            return Principal(found)
    except Exception:  # noqa: BLE001 — attribution must never break a call
        _log.warning("principal resolution failed; falling back to the default profile")
        return Principal("")
    return Principal(CORE)


# --------------------------------------------------------------------------- #
# the gate
# --------------------------------------------------------------------------- #


def allows(principal: Principal, tool: str) -> bool:
    """Whether `principal` may hold `tool`."""
    cap = tool_capability(tool)
    if cap in (EXEC, UNKNOWN):
        return False
    return cap in profile(principal.name, principal.declared)


def narrow(tools, principal: Principal | None = None) -> list[str]:
    """Intersect a requested tool list with the caller's declared capabilities.

    THE enforcement point. Called from `brain.agent()` before the deny list is
    chosen — so a stripped `WebFetch` also flips the selection from `_EXEC_DENY`
    to `_AGENT_DENY` and the tool ends up explicitly DENIED, not merely
    un-allowlisted — and again inside `brain._cc()` as the central backstop for
    every other path into the CLI.

    Only ever removes. Never raises: on any internal failure it returns the
    subset permitted by `DEFAULT_PROFILE`, which is narrower than the caller
    asked for, never wider.
    """
    if not tools:
        return list(tools or [])
    try:
        who = principal or current_principal()
        caps = profile(who.name, who.declared)
        kept, dropped = [], []
        for tool in tools:
            if not isinstance(tool, str):
                dropped.append(str(tool)[:40])   # API-shaped dicts never reach _cc
                continue
            cap = tool_capability(tool)
            if cap not in (EXEC, UNKNOWN) and cap in caps:
                kept.append(tool)
            else:
                dropped.append(tool)
        if dropped:
            _log.warning(
                "capability gate narrowed tools %s",
                log.kv(principal=who.name or "?", dropped=",".join(dropped)[:200],
                       kept=",".join(kept)[:200] or "-"),
            )
        return kept
    except Exception as e:  # noqa: BLE001 — a gate failure must not kill a call
        _log.error("capability gate failed (%s) — applying the default profile", e)
        try:
            return [
                t for t in tools
                if isinstance(t, str) and tool_capability(t) in DEFAULT_PROFILE
            ]
        except Exception:  # noqa: BLE001
            return []


# --------------------------------------------------------------------------- #
# read confinement
# --------------------------------------------------------------------------- #
#
# `brain._cc` used to run every tool loop with `cwd=$HOME` while allowlisting a
# bare `Read`. Empirically (five `claude -p` probes against the installed CLI,
# tabulated in docs/blue-team.md), that combination reads ANY path on the box:
# a BARE `Read` allow rule auto-approves every file, so `--permission-mode
# manual` never gets consulted and `--add-dir` is not a boundary at all. The
# denylist that would have stopped it (`plugins/chat.py`) runs only on the dead
# API backend.
#
# What the probes established about the live CLI:
#   * with the read tools removed from the bare allowlist and re-granted as
#     PATH-SCOPED rules (`Read(//root/**)`), a read outside those roots is
#     DENIED — that is the boundary, verified for Read, Glob and Grep,
#     including the no-path case that defaults to cwd;
#   * `deny` beats `allow`, and deny rules accept path specifiers for `Grep`
#     too (`Grep(//path/**)` blocked a content search) — necessary, because a
#     `Read` deny does not bind `Grep`;
#   * rules must travel in `--settings` JSON: `--allowedTools` /
#     `--disallowedTools` split on commas AND spaces, which would tear
#     `~/Library/Mobile Documents/…` in half. `--add-dir` takes one argv
#     element per directory, so it carries spaces safely.
#
# So confinement is: a narrow cwd, an explicit `--add-dir` set derived from
# config, no bare-`Read` allowlisting outside those roots, plus deny rules over
# the crown jewels as defense in depth.

#: Directories that must never be readable by a brain tool loop, whatever
#: config.json says. Relative to $HOME.
_CROWN_JEWEL_DIRS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config",
    ".claude",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
)

#: Individual files that are as sensitive as any of the directories above.
#: `Library/Messages/chat.db` is called out by NAME rather than by denying the
#: whole `Library/Messages` tree, because `Library/Messages/Attachments` is
#: where every photo and PDF the owner texts Ymir actually lives — the transport
#: hands plugins those raw paths (`transports/imessage.py:_attachments_for`).
#: Denying the folder would break "here's a receipt, log it"; denying the DB
#: keeps the two-way message archive out of reach.
_CROWN_JEWEL_FILES = (
    "Library/Messages/chat.db",
    ".claude.json",
    ".zsh_history",
    ".netrc",
    ".gitconfig",
)

#: Granted alongside the configured roots because the workflows require them:
#: Ymir's own output sandbox, and the iMessage attachment store (see above).
_ALWAYS_ROOTS = ("Library/Messages/Attachments",)

#: When config says "~" (it does, live), $HOME is refused as a root — it
#: contains every crown jewel — and replaced by the owner's CONTENT folders.
#: This is what keeps "read my file" working while `~/.ssh` becomes unreachable.
_HOME_CONTENT = ("Desktop", "Documents", "Downloads", "Movies", "Music",
                 "Pictures", "Public")


#: Read-capable tools whose grant is bounded by `roots` instead of by a bare
#: allow rule. A bare `Read` in `--allowedTools` auto-approves every path on the
#: box — that is the whole finding.
#:
#: `LS` is deliberately NOT here. It is a read tool (`_TOOL_CAP` classes it as
#: PRIVATE_DATA) but nothing in the tree ever asks for it, so it must never
#: acquire an `LS(//root/**)` ALLOW rule — being in this tuple would mint one
#: for every root. It is instead denied by NAME in `plan_call` below, alongside
#: this tuple, whenever the principal holds no private-data leg. Adding it here
#: would trade a deny for a grant.
SCOPED_READ_TOOLS = ("Read", "Glob", "Grep", "NotebookRead")

#: Every local-read tool, including the one that gets no scoped re-grant. This
#: is the set that must be BARE-denied for a principal without `private-data`.
#: Keep it in sync with the PRIVATE_DATA entries of `_TOOL_CAP`.
BARE_READ_DENIES = (*SCOPED_READ_TOOLS, "LS")

#: Hosts a brain WebFetch may never reach. This is `chat.py`'s `_host_is_blocked`
#: intent (loopback / link-local / cloud metadata) ported onto the LIVE path —
#: the live backend never sees the URL, but the CLI does, and a `deny` rule beats
#: every allow rule at every scope. It stops an injected page from making the
#: tool loop pivot to Ymir's own `:8787` API (which holds the web token's
#: authority) or to a cloud metadata endpoint.
EGRESS_DENY_HOSTS = (
    "localhost", "127.0.0.1", "0.0.0.0", "[::1]", "::1",
    "169.254.169.254", "metadata.google.internal", "metadata.goog",
    "100.100.100.200",
)


@dataclass(frozen=True)
class Confinement:
    """The filesystem boundary one `claude -p` call runs inside."""

    cwd: str
    roots: tuple[str, ...] = ()
    deny_rules: tuple[str, ...] = ()
    scoped_tools: tuple[str, ...] = field(default=SCOPED_READ_TOOLS)


def _home() -> str:
    return os.path.realpath(os.path.expanduser("~"))


def _under(path: str, parent: str) -> bool:
    """True if `path` is `parent` or lives inside it."""
    try:
        return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)
    except Exception:  # noqa: BLE001
        return False


def _sensitive_paths() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(directories, files) that no brain tool loop may read.

    Includes Ymir's own secrets: `config.json` holds the web bearer token and
    the autonomy flags; `data/` holds `memory.db`, i.e. the entire two-way
    message archive plus every extracted personal fact.
    """
    home = _home()
    dirs = [os.path.join(home, p) for p in _CROWN_JEWEL_DIRS]
    files = [os.path.join(home, f) for f in _CROWN_JEWEL_FILES]
    try:
        from .config import DATA, ROOT

        files.append(os.path.realpath(str(ROOT / "config.json")))
        dirs.append(os.path.realpath(str(DATA)))
    except Exception:  # noqa: BLE001 — never let an import shape the boundary
        pass
    return tuple(dict.fromkeys(dirs)), tuple(dict.fromkeys(files))


def _sandbox_cwd() -> str:
    """An EMPTY working directory outside the repo.

    Not `~` (the whole point), and deliberately not anything under `ROOT`:
    Claude Code walks up from cwd collecting CLAUDE.md, so a cwd inside the repo
    would pull Ymir's own operator manual into every call, and `~` inherits
    `~/.claude/settings.local.json`'s project-scoped permission grants.
    """
    import tempfile

    for cand in (os.path.join(tempfile.gettempdir(), "ymir-brain"),):
        try:
            os.makedirs(cand, mode=0o700, exist_ok=True)
            return cand
        except OSError:
            continue
    try:
        from .config import WORK

        if os.path.isdir(str(WORK)):
            return str(WORK)
    except Exception:  # noqa: BLE001
        pass
    return tempfile.gettempdir()


def _expand_root(raw: str, home: str, sensitive: tuple[str, ...]) -> list[str]:
    """One configured `file_read_roots` entry → what may actually be granted.

    Config stays in charge of WHAT Ymir may read; these are the two narrowings
    it may not opt out of:
      * a root that is, or lives inside, a crown jewel is refused;
      * a root that CONTAINS crown jewels is too coarse to grant. `~` is exactly
        that (it is what the live config says today), so it is replaced by the
        owner's content folders — "read my files" keeps working, `~/.ssh` and
        `~/ymir/config.json` stop being reachable.
    """
    try:
        path = os.path.realpath(os.path.expanduser(str(raw or "").strip()))
    except Exception:  # noqa: BLE001
        return []
    if not path or path == os.sep:
        return []
    # Never grant anything outside $HOME: no /etc, no /Volumes, no /Library.
    if not _under(path, home):
        _log.warning("file_read_root %s is outside $HOME — ignored", path)
        return []
    if any(_under(path, s) for s in sensitive):
        _log.warning("file_read_root %s overlaps a protected path — ignored", path)
        return []
    if any(_under(s, path) for s in sensitive):
        if path != home:
            # Only $HOME has a meaningful substitution; any other coarse root is
            # refused outright rather than silently reinterpreted.
            _log.warning(
                "file_read_root %s contains protected paths — ignored", path)
            return []
        kept = [os.path.join(path, d) for d in _HOME_CONTENT]
        return [p for p in kept if os.path.isdir(p)]
    return [path] if os.path.isdir(path) else []


_conf_cache: dict = {}


def reset_cache() -> None:
    """Drop the memoized confinement (tests, or after a config reload)."""
    _conf_cache.clear()


def read_confinement(cfg=None) -> Confinement:
    """Build the filesystem boundary for a brain tool loop.

    Derived from `autonomy.file_read_roots` in config.json rather than
    hardcoded, so the owner keeps control of what Ymir can read — with two
    non-negotiable narrowings applied on top: a configured root may not be, sit
    inside, or straddle a crown jewel, and `~` expands to content folders
    instead of the whole home directory.

    Best-effort: any failure yields the work sandbox alone, which is the
    narrowest useful answer, never `$HOME`.
    """
    cwd = _sandbox_cwd()
    try:
        home = _home()
        jewel_dirs, jewel_files = _sensitive_paths()
        sensitive = jewel_dirs + jewel_files
        raw_roots = []
        extras = getattr(cfg, "extras", None) or {}
        if isinstance(extras, dict):
            block = extras.get("autonomy") or {}
            if isinstance(block, dict):
                raw_roots = list(block.get("file_read_roots") or [])
        if not raw_roots:
            raw_roots = ["~"]
        key = (home, cwd, tuple(str(r) for r in raw_roots))
        hit = _conf_cache.get(key)
        if hit is not None:
            return hit
        roots: list[str] = []
        for raw in raw_roots:
            for path in _expand_root(raw, home, sensitive):
                if path not in roots:
                    roots.append(path)
        # Ymir's own sandbox is always readable: plugins write reports there and
        # then ask the model about them. It contains no secrets.
        try:
            from .config import WORK

            work = os.path.realpath(str(WORK))
            if os.path.isdir(work) and work not in roots:
                roots.append(work)
        except Exception:  # noqa: BLE001
            pass
        for rel in _ALWAYS_ROOTS:
            path = os.path.join(home, rel)
            if os.path.isdir(path) and path not in roots:
                roots.append(path)
        deny: list[str] = []
        # Deny rules beat allow rules at every scope (verified), so these hold
        # even if a root ever overlaps one of them. Emitted for EVERY
        # read-capable tool because a `Read` deny does not bind `Grep` — the
        # probe showed a bare-allowed Grep happily reading outside the roots.
        for tool in SCOPED_READ_TOOLS:
            for path in jewel_dirs:
                deny.append(f"{tool}({_rule_path(path)})")
            for path in jewel_files:
                exact = "//" + path.lstrip("/")
                deny.append(f"{tool}({exact})")
                deny.append(f"{tool}({exact}*)")   # chat.db-wal / -shm
        conf = Confinement(cwd=cwd, roots=tuple(roots), deny_rules=tuple(deny))
        _conf_cache[key] = conf
        return conf
    except Exception as e:  # noqa: BLE001
        _log.error("read confinement fell back to the work sandbox: %s", e)
        try:
            from .config import WORK

            return Confinement(cwd=cwd, roots=(str(WORK),))
        except Exception:  # noqa: BLE001
            return Confinement(cwd=cwd)


# --------------------------------------------------------------------------- #
# the call plan — how a manifest entry becomes CLI flags
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CallPlan:
    """Everything the boundary contributes to one `claude -p` invocation.

    Three mechanisms, all verified against the installed CLI (see the probe log
    in docs/blue-team.md), all narrowing-only:

    1. `allowed`   — the requested list intersected with the manifest, with the
                     read tools REMOVED from the bare auto-approve list.
    2. `settings`  — `permissions.allow` re-grants each requested read tool
                     scoped to the confinement roots (`Read(//root/**)`), and
                     `permissions.deny` carries the crown jewels, the SSRF hosts,
                     and a bare deny for every capability the principal does not
                     hold. A bare deny removes the tool from the model's context
                     entirely — stronger than leaving it un-allowlisted.
    3. `cwd` / `add_dirs` — the workspace itself, and it is part of the grant:
                     `add_dirs` is EMPTY for a principal without `private-data`,
                     so a guest-facing call never carries the owner's content
                     folders (or the iMessage attachment store) into the CLI's
                     workspace — nor the context files Claude Code discovers
                     inside them.

    The JSON form matters: `--allowedTools`/`--disallowedTools` split on commas
    AND spaces, so a rule naming `~/Library/Mobile Documents/…` would be torn in
    half on the command line. `--settings` carries a JSON array, which does not.
    """

    allowed: tuple[str, ...] = ()
    settings: str = ""
    cwd: str = ""
    add_dirs: tuple[str, ...] = ()
    principal: str = ""


def _rule_path(path: str) -> str:
    """Absolute-path permission specifier: `//Users/x/Documents/**`."""
    return "//" + str(path).lstrip("/").rstrip("/") + "/**"


def _egress_domains(cfg) -> tuple[str, ...]:
    """Optional `egress.webfetch_domains` allowlist from config.json.

    EMPTY BY DEFAULT, and that is a deliberate, documented decision rather than
    an oversight: `worldbrief`/`markets` fetch whatever the search step surfaced,
    so a fixed domain list would break the briefs on day one. The mechanism is
    real and verified (`WebFetch(domain:…)` allow rules deny every other host
    under `--permission-mode manual`); the POLICY is the owner's to set. Until
    he sets it, unconstrained WebFetch is a residual risk recorded in
    docs/blue-team.md — not a control this module pretends to have.
    """
    try:
        extras = getattr(cfg, "extras", None) or {}
        block = extras.get("egress") or {} if isinstance(extras, dict) else {}
        raw = block.get("webfetch_domains") or [] if isinstance(block, dict) else []
        out = tuple(str(d).strip() for d in raw if str(d).strip())
        return out
    except Exception:  # noqa: BLE001
        return ()


def plan_call(tools, cfg=None, principal: Principal | None = None) -> CallPlan:
    """Turn a requested tool list into the narrowed, confined invocation.

    Best-effort: on any internal failure the plan degrades to "the requested
    tools, minus anything the default profile would not hold, with no
    confinement flags" — i.e. today's posture, never a wider one.
    """
    try:
        who = principal or current_principal()
        conf = read_confinement(cfg)
        caps = profile(who.name, who.declared)
        kept = narrow(tools, who)

        allow_rules: list[str] = []
        bare: list[str] = []
        domains = _egress_domains(cfg)
        for tool in kept:
            base = tool.split("(", 1)[0].strip()
            if base in conf.scoped_tools:
                # Confined re-grant: readable inside the roots, denied outside.
                allow_rules += [f"{base}({_rule_path(r)})" for r in conf.roots]
            elif base in BARE_READ_DENIES:
                # A read tool with NO scoped form — `LS`. It must never reach
                # the bare auto-approve list: a bare read allow rule
                # auto-approves every path on the box (the finding this whole
                # module exists for) and, unlike the scoped tools, there is no
                # `LS(//root/**)` to re-grant it with. Dropped, so manual mode
                # denies it for a principal that holds the read leg and the
                # bare deny below removes it outright for one that does not.
                continue
            elif base == "WebFetch" and domains:
                allow_rules += [f"WebFetch(domain:{d})" for d in domains]
            else:
                bare.append(tool)

        deny_rules: list[str] = list(conf.deny_rules)
        deny_rules += [f"WebFetch(domain:{h})" for h in EGRESS_DENY_HOSTS]
        # Capability denies: a bare tool name in `permissions.deny` removes the
        # tool from the model's context. This is what makes the manifest
        # structural rather than advisory — a principal without `private-data`
        # does not merely fail to auto-approve a read, it has no read tool.
        if who.name != CORE:
            if PRIVATE_DATA not in caps:
                # BARE_READ_DENIES, not SCOPED_READ_TOOLS: `LS` is a read tool
                # with no scoped re-grant, so leaving it off this list left it
                # denied by NOTHING — no bare deny, no path rule — on the one
                # guest-reachable path that runs a real tool loop (the in-chat
                # brief). "Un-allowlisted under manual mode" was the whole of
                # its protection there, and that is the same fallthrough
                # argument brain.py's deny lists exist to refuse.
                deny_rules += list(BARE_READ_DENIES)
            if SEARCH not in caps:
                deny_rules.append("WebSearch")
            if NETWORK not in caps:
                deny_rules.append("WebFetch")
            if MAIL not in caps and MAIL_WRITE not in caps:
                deny_rules.append("mcp__*")

        # THE WORKSPACE IS PART OF THE GRANT, not scenery. Until now `add_dirs`
        # was `conf.roots` unconditionally: caps decided the deny rules but
        # never the workspace, so a principal holding NO read leg at all — a
        # standard guest message, a guest brief — still carried `--add-dir`
        # over the owner's Desktop/Documents/Downloads/Movies/Music/Pictures/
        # Public AND ~/Library/Messages/Attachments (every photo and PDF ever
        # texted to Ymir). That buys such a principal nothing it is allowed to
        # use, and it is exactly the surface an un-denied read tool points at.
        # Claude Code also DISCOVERS context files (a CLAUDE.md sitting in
        # ~/Documents) inside added directories, so the workspace leaks even
        # without a tool call. Gate it on the same capability the read grant
        # itself is gated on; owner principals (and `<core>`, which holds the
        # full profile) are unaffected.
        dirs = conf.roots if PRIVATE_DATA in caps else ()

        allow_rules = list(dict.fromkeys(allow_rules))
        deny_rules = list(dict.fromkeys(deny_rules))
        settings = ""
        if allow_rules or deny_rules:
            import json as _json

            settings = _json.dumps(
                {"permissions": {"allow": allow_rules, "deny": deny_rules}},
                separators=(",", ":"),
            )
        return CallPlan(
            allowed=tuple(bare),
            settings=settings,
            cwd=conf.cwd,
            add_dirs=tuple(dirs),
            principal=who.name,
        )
    except Exception as e:  # noqa: BLE001 — the boundary must never break a call
        _log.error("call plan failed (%s) — falling back to the narrowed list", e)
        return CallPlan(allowed=tuple(narrow(tools)))
