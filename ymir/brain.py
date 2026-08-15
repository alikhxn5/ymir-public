"""Ymir's brain — async Anthropic client with routing and chat.

LLM-first routing: instead of Jarvis's ~30 regexes, every non-obvious
message is classified by the routing model against the live plugin
registry, with conversation history in context. A handful of deterministic
gates (bare URLs, explicit trigger prefixes) skip the API call entirely.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time

import httpx

from . import capabilities, families, log, persona, provider_health
from .config import Config
from .local import LocalBrain, log_shadow

_log = log.get("brain")

API = "https://api.anthropic.com/v1/messages"
VERSION = "2023-06-01"

# Deterministic gates — the only regexes allowed in Ymir routing.
_URL_SOUNDCLOUD = re.compile(r"https?://(on\.)?soundcloud\.com/\S+", re.I)
_URL_YOUTUBE = re.compile(r"https?://(www\.|m\.)?(youtube\.com|youtu\.be)/\S+", re.I)

# Terse-command aliases → intent. Exact whole-message matches only, so Watch/
# Shortcuts one-tap commands are instant and never misroute. Natural-language
# phrasings still go through the LLM router.
_ALIASES = {
    "brief": "morningbrief", "morning brief": "morningbrief",
    "daily brief": "morningbrief", "rundown": "morningbrief",
    "due": "canvas", "what's due": "canvas", "whats due": "canvas",
    "deadlines": "canvas", "assignments": "canvas",
    "news": "worldbrief", "world news": "worldbrief", "world brief": "worldbrief",
    "what's going on": "worldbrief", "whats going on": "worldbrief",
    "catch me up": "worldbrief",
    "health": "health", "how's my health": "health", "hows my health": "health",
    "vitals": "health", "my health": "health",
    "watching": "proactive", "what are you watching": "proactive",
    "proactive status": "proactive",
    "selfcheck": "selfcheck", "self check": "selfcheck",
    "diagnostics": "selfcheck", "self test": "selfcheck",
    "status": "status", "ymir status": "status",
    "sync soundcloud": "soundcloud_sync", "sync my soundcloud": "soundcloud_sync",
    "sync my soundcloud likes": "soundcloud_sync", "sync likes": "soundcloud_sync",
    "help": "help", "what can you do": "help",
    "ps": "ps", "agents": "ps", "list agents": "ps",
}


class BrainError(Exception):
    """A model call that produced no answer.

    ``category`` is the machine-readable reason, the same vocabulary
    `_cli_failure_detail` assigns and `provider_health` records. The exception
    TEXT is a diagnostic: it carries the exit code and a scrubbed tail of what
    the CLI printed, which belongs in the log and nowhere near a person. Code
    that has to tell the owner what happened calls `failure_sentence(err)`.

    A raise site whose message was already written FOR the owner passes it as
    ``sentence`` as well, so the category sentence does not overwrite something
    more specific with something vaguer.
    """

    category = "unknown"
    sentence = ""

    def __init__(self, *args, category: str = "", sentence: str = ""):
        super().__init__(*args)
        if category:
            self.category = category
        if sentence:
            self.sentence = sentence


class BrainUnavailable(BrainError):
    """The call never reached the model: no CLI, no subprocess, no quota spent.

    The ONLY failure class a caller may safely refund/retry for free. Everything
    else (timeout, non-zero exit, is_error) means a `claude -p` child ran and
    the user's Max quota was genuinely consumed."""

    category = "unavailable"


class BrainTimeout(BrainError):
    """`claude -p` ran to the caller's deadline and was killed. Quota SPENT."""

    category = "timeout"


#: What the owner is told when a model call fails, keyed by the category the
#: classifier already assigned. One sentence per category on purpose: a quota
#: problem waits, an auth problem needs him at the keyboard, a capacity problem
#: needs nothing at all, and a single generic "the model failed" would send him
#: hunting through the log to find out which of those he is looking at.
FAILURE_SENTENCES = {
    "auth": ("My Claude login isn't valid anymore, so the call was refused."
             " Run claude on the Mac, sign in again, and resend this."),
    "quota": ("That hit the Claude usage limit, so nothing ran. The limit"
              " resets on its own; try again later, or ask for something"
              " smaller."),
    "capacity": ("Claude is overloaded right now and turned the call away."
                 " Nothing is wrong on your end. Try again in a few minutes."),
    "network": ("I couldn't reach Claude over the network. Check the Mac's"
                " connection and send it again."),
    "configuration": ("My Claude setup is rejecting calls, so this needs a"
                      " config fix before it can work. The specifics are in"
                      " my log."),
    "timeout": ("That call ran past its deadline and I stopped it, so the"
                " answer never arrived. Try again, or ask for a smaller"
                " piece of it."),
    "unavailable": ("I couldn't start Claude at all, so nothing ran and"
                    " nothing was spent. Check that the claude CLI is"
                    " installed and on my PATH."),
    "backoff": ("I've paused Claude calls for a moment because the last few"
                " failed. Send this again shortly."),
    "protocol": ("Claude answered with something I couldn't read, so I have"
                 " no result to give you. Try again; if it repeats, it's in"
                 " my log."),
    "unknown": ("The Claude call failed and I can't tell why from here."
                " Try again, and if it keeps failing the details are in my"
                " log."),
}


def failure_sentence(err: Exception) -> str:
    """Plain language for a brain failure, chosen by its category.

    Takes any exception so a caller in an `except` block never has to guard
    the type: anything without a known category gets the unknown sentence.
    """
    own = getattr(err, "sentence", "")
    if own:
        return own
    category = getattr(err, "category", "") or "unknown"
    return FAILURE_SENTENCES.get(category, FAILURE_SENTENCES["unknown"])


# Base persona for plain chat. Module-level so the Pillar-5 prompt-discipline
# tests can guard the grounded-refusal lines. The [HIGH]/[MED]/[LOW] trust
# tags stay an AGENT-side convention (kernel prompts + grounding audits) —
# they are plumbing, not voice, and the owner asked for the voice of a
# normal person (2026-07-28). The honesty contract survives the rewrite:
# uncertainty gets said in plain words, and no source still means no claim.
_CHAT_BASE = (
    "You are Ymir, texting with the one person you work for. Sound like a"
    " sharp friend, not a corporate assistant: contractions, plain words,"
    " short messages, no filler, no markdown tables, no headers, no bracket"
    " tags like [HIGH]. You have conversation memory: earlier turns are"
    " provided. Honesty still beats polish: when a researched claim is"
    " load-bearing, say in plain words how solid it is ('solid source',"
    " 'couldn't verify this one'); if you couldn't find an authoritative"
    " source, say that straight out instead of guessing. A plain 'not sure'"
    " beats a dressed-up guess."
)


# ---- Structural tool locks for the headless `claude -p` backend -------------
# `--allowedTools` is only an AUTO-APPROVE list: in headless mode, tools NOT in
# it fall through to the CLI's default permission classifier, which will happily
# auto-run "safe" commands like Bash `whoami`/`hostname`. So an allowlist alone
# does NOT prevent an agent from running shell or writing files. We enforce the
# lock structurally with `--permission-mode manual` (deny-by-default: nothing
# auto-approves outside the allowlist, and headless can't prompt, so it denies)
# PLUS an explicit `--disallowedTools` deny list (which always wins) as
# defense-in-depth. This is the same mechanism device.py/devjob.py already use.
#
# Execution / write / subagent tools — Ymir's assistant chat must never run
# these; shell + device control go through the explicit device/devjob paths.
_EXEC_DENY = "Bash,BashOutput,KillShell,Write,Edit,MultiEdit,NotebookEdit,Task"
# Autonomous kernel agents additionally lose WebFetch — an agent-chosen outbound
# GET is a third-party channel (lethal-trifecta exfil path). WebSearch stays
# (curated results, no agent-chosen URL). This makes the "agents only ever talk
# to their owner" guarantee structural, not prompt-deep.
_AGENT_DENY = _EXEC_DENY + ",WebFetch"
# Judges (verify/grounding passes) evaluate text DERIVED FROM untrusted web
# content, so they get NO tools at all — not even reads or search. A prompt
# injection inside the judged text can then only bias a JSON verdict (which
# still goes nowhere but the owner), never trigger a fetch or exec.
# NotebookRead and LS are read tools too (capabilities._TOOL_CAP classes both as
# PRIVATE_DATA); leaving them off the list left the judge/guest posture resting
# entirely on "manual mode denies a tool with no allow rule". Closed explicitly.
_JUDGE_DENY = _AGENT_DENY + ",WebSearch,Read,Glob,Grep,NotebookRead,LS"
# Trusted guests (owner-flagged `tier: "trusted"` in config.json) get exactly
# one tool back: WebSearch. Everything else in the judge posture stays denied —
# including the explicit LS deny, which manual-mode fallthrough alone would not
# cover (LS has no bare capability deny in plan_call). _JUDGE_DENY itself can't
# be reused here: deny beats allow, so its WebSearch entry would kill the one
# tool this tier exists to grant.
_TRUSTED_GUEST_DENY = _AGENT_DENY + ",Read,Glob,Grep,NotebookRead,LS"
# In-chat GUEST BRIEFS (guestbrief, kinbrief) are the one guest-reachable
# path that runs a REAL agent tool loop: the prompt is assembled from text a
# guest typed and the loop then ingests untrusted WebSearch results. They ask
# for WebSearch only, so `agent()` used to fall through to _AGENT_DENY — which
# names no read tool at all — leaving every local read resting on "manual mode
# denies a tool with no allow rule". That is the same fallthrough argument the
# judge and trusted-guest postures above already refuse, and LS was the case
# where nothing else caught it: plan_call's bare denies covered Read/Glob/Grep/
# NotebookRead, LS is deliberately absent from SCOPED_READ_TOOLS (so it gets no
# path rule either), and the result was a read tool denied by NOTHING pointed
# at an --add-dir workspace over the owner's home content folders. Both legs
# are closed now (capabilities.BARE_READ_DENIES + the gated workspace); this
# constant is the second, independent one, stated in the deny list where the
# lock is primary.
_BRIEF_DENY = _AGENT_DENY + ",Read,Glob,Grep,NotebookRead,LS"
# The VOICE REWRITE (ymir/humanizer.py) is the judge posture again, stated as
# its own constant because the pressure on it comes from a different direction.
# Every other entry answers back to the owner. This one's OUTPUT is SENT: the
# draft handed in is derived from a third party's message (inbox.py builds it
# from an inbound Gmail thread) and what comes back goes to that same third
# party under the owner's name. So an injection inside the rewritten text sits
# on both ends of one call, and a read tool would let the person who wrote the
# injection ask for a file and receive it by return mail. Denied here for the
# same reason judge() denies them, tool by tool: WebSearch and WebFetch because
# a rewrite has nothing to look up, Read/Glob/Grep/NotebookRead/LS because there
# is nothing on this machine a voice edit needs to open, and everything in
# _AGENT_DENY because a wording pass must never write or execute. Written out
# rather than aliased to _JUDGE_DENY: that constant belongs to the kernel's
# verify pass and is free to change for the kernel's reasons, which are not
# these.
_REWRITE_DENY = _AGENT_DENY + ",WebSearch,Read,Glob,Grep,NotebookRead,LS"


def _find_claude() -> str:
    """Locate the claude CLI even when PATH is minimal (launchd)."""
    exe = shutil.which("claude")
    if exe:
        return exe
    for cand in (os.path.expanduser("~/.local/bin/claude"),
                 "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.path.exists(cand):
            return cand
    return ""


def _cli_failure_detail(out: bytes, err: bytes, returncode: int) -> tuple[str, str]:
    """Return a redacted ``(category, detail)`` for a failed Claude process.

    Claude Code sometimes writes structured failures to stdout while leaving
    stderr empty.  The old error path inspected stderr only, turning auth,
    quota and configuration failures into the useless ``claude-code failed:``.
    Prefer JSON result/message fields, then stderr, then a bounded stdout tail.
    """
    stdout = out.decode(errors="replace").strip()
    stderr = err.decode(errors="replace").strip()
    candidates: list[str] = []
    if stdout:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            for key in ("result", "error", "message"):
                value = payload.get(key)
                if value:
                    candidates.append(str(value))
                    break
    if stderr:
        candidates.insert(0, stderr)
    if not candidates and stdout:
        candidates.append(stdout)
    raw = candidates[0] if candidates else "no diagnostic output"
    detail = log.scrub(" ".join(raw.split()))[-300:]
    low = detail.lower()
    if any(x in low for x in ("log in", "login", "auth", "unauthorized", "expired")):
        category = "auth"
    elif any(x in low for x in ("usage limit", "quota", "rate limit", "too many requests")):
        category = "quota"
    elif any(x in low for x in ("capacity", "overloaded", "temporarily unavailable")):
        category = "capacity"
    elif any(x in low for x in ("network", "dns", "connect", "timed out", "timeout")):
        category = "network"
    elif any(x in low for x in ("config", "settings", "plugin", "mcp")):
        category = "configuration"
    else:
        category = "unknown"
    return category, f"category={category} exit={returncode} detail={detail}"


class Brain:
    def __init__(self, cfg: Config, usage=None, memory=None):
        self.cfg = cfg
        self.usage = usage  # optional ymir.usage.Usage
        self.memory = memory  # optional ymir.memory.Memory — long-term facts
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
        # Optional local routing PRE-TIER (Ollama). Constructed unconditionally
        # but inert unless cfg.local.enabled — it allocates no connection pool
        # and opens no socket until something actually routes through it. This
        # does NOT touch models.backend: Claude stays Max-plan-only.
        self.local = LocalBrain(cfg.local) if getattr(cfg, "local", None) else None

    def _with_facts(
        self,
        system: str,
        chat_id: str | None,
        query: str = "",
        intent: str = "",
    ) -> str:
        """Prepend long-term facts (chat-scoped) and learnings (global, external-
        signal-driven guidance) to a system prompt, if available.

        `query` is the message being answered and `intent` the routed intent, if
        the caller knows it: memory uses them to gate WHICH lessons/facts get
        injected (deterministic keyword scoring in Python — no extra model call).
        Both are optional; with neither, memory falls back to recency order.
        The caller's own `system` text is always preserved and appended after
        the memory blocks — that contract is what plugins/skills rely on.

        This is also the ONE injection seam for Ymir's own persona
        (ymir/persona.py): static committed text, config-gated
        (extras["persona"]["enabled"]), composed ahead of the memory blocks.
        Pure string assembly riding this existing call — zero added LLM
        calls, and never derived from anyone's writing or history.
        """
        blocks: list[str] = []
        try:
            p = persona.render(self.cfg.extras, inbound=query)
        except Exception:  # noqa: BLE001 — persona must never break a call
            p = ""
        if p:
            blocks.append(p)
        if self.memory:
            try:
                if chat_id:
                    try:
                        facts = self.memory.render_facts(chat_id, query=query)
                    except TypeError:  # older/stubbed Memory without the kwarg
                        facts = self.memory.render_facts(chat_id)
                    if facts:
                        blocks.append(facts)
                # Rolled-up conversation digests (day/week/month — the rollups
                # plugin). Private data like facts/learnings: this whole merge
                # is already suppressed for WebFetch-capable loops (see
                # agent()), so digests inherit exactly the same exfil
                # protection. Defensive getattr: a stubbed Memory without the
                # method stays valid.
                render_rollups = getattr(self.memory, "render_rollups", None)
                if callable(render_rollups):
                    try:
                        digests = render_rollups()
                    except Exception:  # noqa: BLE001 — digests must never break a call
                        digests = ""
                    if digests:
                        blocks.append(digests)
                try:
                    learned = self.memory.render_learnings(query=query, intent=intent)
                except TypeError:      # older/stubbed Memory without the kwargs
                    learned = self.memory.render_learnings()
                if learned:
                    blocks.append(learned)
            except Exception:  # noqa: BLE001 — memory must never break a call
                pass           # persona block (if any) still applies
        if not blocks:
            return system
        prefix = "\n\n".join(blocks)
        return f"{prefix}\n\n{system}" if system else prefix

    async def close(self):
        if self.local is not None:
            await self.local.close()   # total by contract — cannot raise
        await self._client.aclose()

    # ------------------------------------------ claude-code backend (Max plan)

    @property
    def cc(self) -> bool:
        return self.cfg.models.backend == "claude-code"

    def _subprocess_env(self, thinking: bool = True,
                        thinking_tokens: int | None = None) -> dict:
        """Env for a `claude -p` child: API keys are ALWAYS stripped (a stale
        key must never override the Max subscription); MAX_THINKING_TOKENS is
        set for reasoning calls and removed otherwise (routing must stay
        fast — it only picks an intent).

        ``thinking_tokens`` overrides the configured budget for ONE call — the
        architect's lever (deliberate()). None keeps today's exact behavior."""
        env = {k: v for k, v in os.environ.items()
               if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        budget = (thinking_tokens if thinking_tokens is not None
                  else getattr(self.cfg.models, "thinking_tokens", 0) or 0)
        if thinking and budget > 0:
            env["MAX_THINKING_TOKENS"] = str(budget)
        else:
            env.pop("MAX_THINKING_TOKENS", None)
        return env

    async def _cc(
        self,
        prompt: str,
        system: str = "",
        model: str = "",
        allowed_tools: list[str] | None = None,
        disallowed_tools: str = "",
        permission_mode: str = "",
        timeout: float = 240.0,
        thinking: bool = True,
        thinking_tokens: int | None = None,
    ) -> str:
        """One headless `claude -p` call — runs on the user's Claude plan.

        No API key involved: auth comes from the Claude Code login in the
        keychain. ANTHROPIC_API_KEY is stripped from the env so a stale key
        can never override the subscription.

        ``disallowed_tools`` (comma-joined) and ``permission_mode`` structurally
        constrain the tool loop — see _EXEC_DENY / _AGENT_DENY. An allowlist
        alone is NOT a lock; callers that need a real restriction must pass a
        deny list and permission_mode="manual".

        THE CAPABILITY BOUNDARY (Phase 3) is applied here, centrally, so every
        path into the CLI passes through it — `agent()`, `chat()`, `judge()`,
        routing, and anything added later. `capabilities.plan_call` intersects
        the requested tools with the calling plugin's declared manifest entry,
        confines the read leg to the configured roots (instead of the whole of
        `$HOME`, which is what `cwd=~` plus a bare `Read` allow rule bought), and
        emits a `--settings` permission block whose deny rules cover the crown
        jewels and the SSRF hosts. It never adds a tool and never widens a
        grant; `--disallowedTools` and `--permission-mode manual` below are
        untouched and still the primary lock.

        ``thinking_tokens`` (None = use the configured budget) lets ONE caller
        buy more extended thinking for a single call without changing the
        global default — the architect's compute lever.
        """
        try:
            provider_token = provider_health.before_call()
        except provider_health.CircuitOpen as e:
            # Nothing is broken here: recent calls failed and the circuit is
            # holding new ones back so a provider that is already unhappy does
            # not get hammered. Saying "I couldn't start Claude" (the generic
            # unavailable line) would send him to check a PATH that is fine.
            wait = max(1, int(round(e.retry_seconds)))
            raise BrainUnavailable(
                str(e), category="backoff",
                sentence=(f"I've paused Claude calls for about {wait}s because"
                          " the last few failed. Send this again after that."),
            ) from e
        exe = _find_claude()
        if not exe:
            # BrainUnavailable, not BrainError: nothing ran, so a caller that
            # metered this call may give the quota back.
            provider_health.record_failure(
                provider_token, "missing-cli", "claude CLI not found on PATH",
                exit_code=None,
            )
            raise BrainUnavailable(
                "claude CLI not found on PATH — needed for the Max-plan backend.")
        plan = capabilities.plan_call(allowed_tools, self.cfg)
        # Keep daemon calls hermetic WITHOUT `--bare`.  Claude Code 2.1.220's
        # own help is explicit that bare mode never reads OAuth/keychain auth;
        # Ymir runs on the owner's Claude Max login, so bare mode makes every
        # production call fail before the model starts.
        #
        # Ordinary calls use safe mode, which preserves Anthropic auth while
        # disabling CLAUDE.md, skills, plugins, hooks, MCP, and other ambient
        # customizations.  Mail/calendar calls are the one exception: safe mode
        # also removes the claude.ai connectors they intentionally need.  For
        # those calls only, load no user/project/local settings and disable
        # slash commands and session persistence. We deliberately do NOT pass
        # `--strict-mcp-config` there: its documented contract is to retain
        # only servers named by `--mcp-config`, while the working Gmail and
        # Calendar servers are account-managed claude.ai connectors. The
        # central capability plan plus manual permission mode still allowlists
        # only the exact connector tools the inbox operation requested.
        connector_call = any(
            capabilities.tool_capability(tool)
            in (capabilities.MAIL, capabilities.MAIL_WRITE)
            for tool in plan.allowed
        )
        cmd = [
            exe, "-p", prompt,
            "--output-format", "json",
        ]
        if connector_call:
            cmd += [
                "--setting-sources", "",
                "--disable-slash-commands",
                "--no-session-persistence",
            ]
        else:
            cmd += [
                "--safe-mode",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--no-session-persistence",
            ]
        if model:
            cmd += ["--model", model]
        if system:
            cmd += ["--append-system-prompt", system]
        if plan.allowed:
            cmd += ["--allowedTools", ",".join(plan.allowed)]
        if disallowed_tools:
            cmd += ["--disallowedTools", disallowed_tools]
        if permission_mode:
            cmd += ["--permission-mode", permission_mode]
        if plan.add_dirs:
            # Variadic and one argv element per directory — the only form that
            # survives a root with a space in it (iCloud Drive).
            cmd += ["--add-dir", *plan.add_dirs]
        if plan.settings:
            cmd += ["--settings", plan.settings]
        env = self._subprocess_env(thinking, thinking_tokens)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=plan.cwd or str(os.path.expanduser("~")),
            )
        except OSError as e:
            detail = log.scrub(str(e))[:300]
            provider_health.record_failure(
                provider_token, "spawn", detail, exit_code=None
            )
            raise BrainUnavailable(f"claude CLI could not start: {detail}") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            # Distinguishable on purpose: the child DID run for the full
            # timeout, so metered callers must charge this, not refund it.
            provider_health.record_failure(
                provider_token, "timeout",
                f"claude-code call timed out after {timeout:.0f}s",
                exit_code=None,
            )
            raise BrainTimeout(f"claude-code call timed out after {timeout:.0f}s")
        except asyncio.CancelledError:
            # An agent kill / kernel deadline cancels this await. Kill the child
            # so the `claude -p` subprocess stops burning Max quota, then re-raise.
            proc.kill()
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass
            provider_health.abandon(provider_token)
            raise
        if proc.returncode != 0:
            category, detail = _cli_failure_detail(out, err, proc.returncode)
            provider_health.record_failure(
                provider_token, category, detail, exit_code=proc.returncode
            )
            raise BrainError(f"claude-code failed: {detail}", category=category)
        try:
            data = json.loads(out.decode())
        except json.JSONDecodeError:
            detail = log.scrub(repr(out[:200]))
            provider_health.record_failure(
                provider_token, "protocol", detail, exit_code=proc.returncode
            )
            raise BrainError(f"claude-code returned non-JSON: {detail}",
                             category="protocol")
        if data.get("is_error"):
            detail = log.scrub(str(data.get("result")))[:300]
            category, diagnostic = _cli_failure_detail(
                out, detail.encode(), proc.returncode
            )
            provider_health.record_failure(
                provider_token, category, diagnostic, exit_code=proc.returncode
            )
            raise BrainError(f"claude-code error: {diagnostic}", category=category)
        provider_health.record_success(provider_token)
        if self.usage:
            u = data.get("usage", {})
            self.usage.record(
                model or "claude-code",
                u.get("input_tokens", 0), u.get("output_tokens", 0),
            )
        return (data.get("result") or "").strip()

    async def agent(
        self,
        prompt: str,
        system: str = "",
        tools: list[str] | None = None,
        history: list[dict] | None = None,
        max_tokens: int = 4000,
        cwd: str | None = None,
        chat_id: str | None = None,
        intent: str = "",
        owner_facts: bool = True,
        thinking: bool = True,
        model: str = "",
    ) -> str:
        """Agentic request. On the Max-plan backend this is a native
        `claude -p` tool loop (Read/Write/Bash/Web…). On the API backend it
        degrades to a plain chat (no tool loop without credits).

        `owner_facts=False` suppresses the private-memory merge unconditionally.
        Pass it whenever the OUTPUT of this call is shown to someone who is not
        the owner. The tool-based rule below decides when facts are safe from
        being EXFILTRATED, which silently assumes the reply itself goes to the
        owner; a brief written for a third party breaks that assumption, and a
        WebSearch-only tool set would otherwise turn the merge back on.

        `thinking` and `model` pass straight through to _cc (the defaults keep
        the reasoning model with extended thinking on); background watch jobs
        pass thinking=False so a routine poll skips the thinking budget."""
        if self.cc:
            # tools=None → safe research defaults. tools=[] means the caller
            # wants NO tools: no --allowedTools flag is emitted, and with
            # permission_mode="manual" (deny-by-default) every tool request
            # denies — the judge() posture. An empty list must NEVER fall back
            # to the defaults (`tools or [...]` treated [] as falsy and handed
            # such callers Read/Glob/Grep/WebSearch over $HOME).
            allowed = tools if tools is not None else ["Read", "Glob", "Grep", "WebSearch"]
            # CAPABILITY MANIFEST (Phase 3). Intersect what the caller asked for
            # with what its plugin DECLARED in ymir/capabilities.py. Removal
            # only — this can never hand a caller a tool it did not request.
            # It runs BEFORE the deny-list selection below on purpose: a plugin
            # that asks for WebFetch without declaring `network` loses it here,
            # so the next line then selects _AGENT_DENY and the tool ends up
            # explicitly DENIED rather than merely un-allowlisted. That is what
            # makes the manifest compose with the lock instead of replacing it.
            who = capabilities.current_principal()
            allowed = capabilities.narrow(allowed, who)
            caps = capabilities.profile(who.name, who.declared)
            # Exec/write tools are ALWAYS denied. WebFetch (an agent-chosen
            # outbound GET = third-party channel) is denied UNLESS the caller
            # explicitly allowlisted it: autonomous kernel agents pass SAFE_TOOLS
            # (no WebFetch) → it's denied; trusted plugin briefs (markets,
            # worldbrief) pass WebFetch → it's allowed. Either way, no Bash.
            #
            # A caller that holds NO private-data leg additionally gets every
            # local read named in the deny list (_BRIEF_DENY) rather than left
            # to manual-mode fallthrough — the guest-brief posture. The
            # condition is the manifest's own, so the deny list and plan_call's
            # bare denies can never disagree about who may read, and a plugin
            # that adds a brief-shaped call site inherits the lock without
            # having to remember it. Nothing is taken from a principal that
            # holds `private-data`: `narrow()` has already stripped the read
            # tools from everyone else's allowlist, so this only states the
            # removal explicitly.
            #
            # `allowed` must be non-empty for the brief branch: an EMPTY
            # allowlist is the judge/guest posture (no allow rule exists for any
            # tool, so manual mode denies uniformly), and those call sites
            # already carry their own full-deny constants. This branch is about
            # a loop that really does run tools — the one the brief runs.
            if "WebFetch" in allowed:
                deny = _EXEC_DENY
            elif allowed and capabilities.PRIVATE_DATA not in caps:
                deny = _BRIEF_DENY
            else:
                deny = _AGENT_DENY
            # Private long-term facts are useful context, but a WebFetch-capable
            # loop that ingests untrusted web content could be prompt-injected
            # into exfiltrating them via an outbound GET. Only merge facts when
            # there is no agent-chosen outbound channel (WebFetch denied); the
            # WebSearch-only posture leaves no reliable exfil path.
            # Recalled LESSONS ride the same path and are private data too, so
            # they are suppressed under exactly the same condition — including
            # the always-on index, which summarizes private content.
            sys_full = (
                system if ("WebFetch" in allowed or not owner_facts)
                else self._with_facts(system, chat_id, query=prompt, intent=intent)
            )
            hist = "\n".join(
                f"{m['role']}: {str(m['content'])[:400]}" for m in (history or [])[-10:]
            )
            full = (f"Conversation so far:\n{hist}\n\n{prompt}" if hist else prompt)
            return await self._cc(
                full, system=sys_full,
                model=model or self.cfg.models.reasoning,
                allowed_tools=allowed,
                disallowed_tools=deny,
                permission_mode="manual",       # deny-by-default outside the allowlist
                timeout=300.0,
                thinking=thinking,
            )
        # API path (no tool loop): chat() merges facts once — pass system raw.
        return await self.chat(prompt, history=history, system=system, max_tokens=max_tokens)

    async def judge(
        self,
        prompt: str,
        system: str = "",
        max_tokens: int = 1024,
        chat_id: str | None = None,
    ) -> str:
        """Tool-FREE judgment call for the kernel's verify/grounding passes.
        Same shape as chat(), but the model gets no tools whatsoever (see
        _JUDGE_DENY) because the judged text embeds untrusted web content."""
        if self.cc:
            return await self._cc(
                prompt, system=system,
                model=self.cfg.models.reasoning,
                disallowed_tools=_JUDGE_DENY,
                permission_mode="manual",   # no allowlist + manual → all tools deny
                timeout=120.0,
            )
        data = await self._call(
            self.cfg.models.reasoning,
            [{"role": "user", "content": prompt}],
            system=system,
            max_tokens=max_tokens,
        )
        return self._text(data)

    async def rewrite(
        self,
        prompt: str,
        system: str = "",
        samples: list[str] | None = None,
        max_tokens: int = 1024,
    ) -> str:
        """Tool-FREE, memory-FREE voice rewrite of text that goes OUT.

        The single caller is ymir/humanizer.py, which rewrites an outbound
        message so it reads as the owner rather than as an AI. Modeled directly
        on judge(), because judge() is the only entry with BOTH zero tools and
        zero memory injection, but named for its purpose so this posture is
        self-documenting and testable (tests/test_humanizer.py):

          - NO tools: no allowlist + ``--permission-mode manual`` +
            ``_REWRITE_DENY`` means every tool request denies. The text being
            rewritten is a reply to a THIRD PARTY and is untrusted in exactly
            the way judged text is, with the extra property that the result is
            mailed back to whoever supplied it.
          - NO owner memory and NO persona: ``_with_facts`` is never called.
            This is the whole reason the method exists. chat() called it
            unconditionally and gated only its FACTS leg (on ``chat_id``), so
            the rolled-up day/week/month digests of the owner's private
            conversations and the global learnings reached a prompt whose
            output becomes an outbound email. chat() also forwarded the prompt
            as ``query``, and ``render_learnings`` scores lessons by keyword
            relevance against it, which handed the sender of an inbound email a
            say in WHICH private lessons loaded. Both legs are gone here
            because there is no call to make them from.
          - NO persona for a second reason: Ymir's persona is Ymir's voice, and
            the entire job of this call is to produce the owner's.
          - NO history. Conversation transcripts are the wrong input for a
            wording pass. The one thing a voice rewrite legitimately needs is
            the owner's OWN past sends, so those arrive through ``samples``, an
            explicit argument a caller has to opt into, and are flattened here.
          - NO capability profile: the call runs inside
            ``capabilities.principal_scope("humanizer", declared=())``, so
            plan_call emits the BARE capability denies and, because the empty
            declaration holds no private-data leg, drops the ``--add-dir``
            workspace over the owner's home content folders. Unscoped, this
            module resolves to ``<core>``, the widest profile in the system.
            Bound here rather than at the call site so a second caller cannot
            forget it, and ``declared=()`` intersects to nothing even if a
            ``humanizer`` manifest entry is ever added.

        Do not route outbound-voice work through chat() or agent(). Both merge
        owner memory, and chat() additionally arms Read/Glob/Grep over the
        owner's home.
        """
        style = "\n".join(f"  • {str(s)[:400]}" for s in (samples or [])[:8])
        full = (
            "Messages the user really sent, as a TONE reference only. Match the"
            " register, never reuse the content:\n"
            f"{style}\n\n{prompt}"
        ) if style else prompt
        with capabilities.principal_scope("humanizer", declared=()):
            if self.cc:
                return await self._cc(
                    full, system=system,
                    model=self.cfg.models.reasoning,
                    disallowed_tools=_REWRITE_DENY,
                    permission_mode="manual",   # no allowlist + manual → all deny
                    # 240.0 is what this path inherited from _cc's default back
                    # when it went through chat(). Tightening it to 180 would
                    # make a rewrite that used to finish at 200s start failing,
                    # and humanize() swallows the error and sends the raw draft,
                    # so the regression would never surface in a log the owner reads.
                    timeout=240.0,
                )
            # API branch: no tools requested, same as judge(). ``max_tokens`` is
            # real only here; the headless CLI has no equivalent flag, which is
            # why the humanizer no longer passes an invented budget.
            data = await self._call(
                self.cfg.models.reasoning,
                [{"role": "user", "content": full}],
                system=system,
                max_tokens=max_tokens,
            )
            return self._text(data)

    async def guest_chat(
        self,
        prompt: str,
        system: str = "",
        history: list[dict] | None = None,
        max_tokens: int = 1024,
    ) -> str:
        """Tool-FREE chat for GUEST transports (non-owner users).

        Modeled directly on judge(), because judge() is the only entry with
        BOTH zero tools and zero memory injection — but named for its purpose
        so the guest lock is self-documenting and testable
        (tests/test_guestweb.py):

          - NO tools: no allowlist + ``--permission-mode manual`` +
            ``_JUDGE_DENY`` means every tool request denies. A guest message
            can never trigger a Read/Bash/WebFetch on the owner's machine.
          - NO owner memory: ``_with_facts`` is never called, so the owner's
            global learnings/facts cannot leak into a guest reply.
          - NO capability profile: the call runs inside
            ``capabilities.principal_scope(GUEST_PRINCIPAL, declared=())``, so
            `plan_call` emits the BARE capability denies
            (Read/Glob/Grep/NotebookRead/WebSearch/WebFetch/mcp__*) instead of
            the `<core>` pass-through it would otherwise resolve to. Bound
            here rather than in the transport so a second guest transport
            cannot forget it.
          - ``history`` is the guest's OWN transcript, flattened into the
            prompt exactly the way chat() does it.

        Do not route guest traffic through chat()/agent() (both inject owner
        memory; chat() also arms Read/Glob/Grep over the owner's home) and do
        not reuse judge() for it (its contract is the kernel's verify pass).
        """
        hist = "\n".join(
            f"{m['role']}: {str(m['content'])[:400]}"
            for m in (history or [])[-12:]
        )
        full = (f"Conversation so far:\n{hist}\n\nuser: {prompt}" if hist else prompt)
        # An untrusted principal must not resolve to CORE (the widest profile in
        # the system, and the one branch of plan_call that emits no bare
        # capability denies at all). Bind the empty-capability guest principal.
        with capabilities.principal_scope(
                capabilities.GUEST_PRINCIPAL, declared=()):
            if self.cc:
                return await self._cc(
                    full, system=system,
                    model=self.cfg.models.reasoning,
                    disallowed_tools=_JUDGE_DENY,
                    permission_mode="manual",   # no allowlist + manual → all deny
                    timeout=180.0,
                )
            data = await self._call(
                self.cfg.models.reasoning,
                [{"role": "user", "content": full}],
                system=system,
                max_tokens=max_tokens,
            )
            return self._text(data)

    async def trusted_guest_chat(
        self,
        prompt: str,
        system: str = "",
        history: list[dict] | None = None,
        max_tokens: int = 1024,
    ) -> str:
        """guest_chat plus exactly one tool: WebSearch. For guests the OWNER
        has marked ``tier: "trusted"`` in config.json — never a default.

        Same shape and same non-negotiables as guest_chat (no owner memory:
        ``_with_facts`` is never called; direct ``_cc``, never agent(), which
        would merge owner facts into the prompt whenever WebFetch is absent
        from the allowlist; history is the guest's own transcript), with three
        deliberate differences:

          - ``allowed_tools=["WebSearch"]`` auto-approves search under manual
            mode. WebSearch returns curated results with no agent-chosen URL,
            so the outbound-exfil leg WebFetch would open stays closed.
          - ``_TRUSTED_GUEST_DENY`` (judge posture minus WebSearch) still
            denies exec/write/subagent/WebFetch and every local read incl. LS.
          - The principal is ``TRUSTED_GUEST_PRINCIPAL`` with declared
            ``(SEARCH,)``, so plan_call keeps its bare Read/Glob/Grep/
            NotebookRead/WebFetch/mcp__* denies and drops only the WebSearch
            one. GUEST_PRINCIPAL can't be widened via ``declared`` (it only
            narrows); the manifest entry is the single widening authority.

        Searches ingest third-party web content into a guest-facing loop, so
        the ``system`` string must never carry owner facts LEARNED BY THE
        SYSTEM: no `_with_facts`, no memory, no learnings. An owner-authored
        persona in config.json is a different thing and is allowed — the owner
        wrote it for this specific guest and chose what it says. Treat whatever
        is in it as readable by anyone who gets hold of the invite link, and
        keep it to that standard.
        """
        hist = "\n".join(
            f"{m['role']}: {str(m['content'])[:400]}"
            for m in (history or [])[-12:]
        )
        full = (f"Conversation so far:\n{hist}\n\nuser: {prompt}" if hist else prompt)
        with capabilities.principal_scope(
                capabilities.TRUSTED_GUEST_PRINCIPAL,
                declared=(capabilities.SEARCH,)):
            if self.cc:
                return await self._cc(
                    full, system=system,
                    model=self.cfg.models.reasoning,
                    allowed_tools=["WebSearch"],
                    disallowed_tools=_TRUSTED_GUEST_DENY,
                    permission_mode="manual",
                    timeout=240.0,
                )
            data = await self._call(
                self.cfg.models.reasoning,
                [{"role": "user", "content": full}],
                system=system,
                max_tokens=max_tokens,
            )
            return self._text(data)

    async def deliberate(
        self,
        prompt: str,
        system: str = "",
        max_tokens: int = 4096,
        chat_id: str | None = None,
        timeout: float = 300.0,
    ) -> str:
        """Maximum-compute, tool-FREE reasoning — the kernel architect's call.

        Same lock as judge() (no tools at all: the text it reasons over embeds
        untrusted web content), but on the architect model with its own, much
        larger thinking budget and a longer timeout. This does not add a call
        to the common path — it replaces the synthesis call the orchestrator
        already makes.
        """
        if self.cc:
            return await self._cc(
                prompt, system=system,
                model=(self.cfg.models.architect or self.cfg.models.reasoning),
                disallowed_tools=_JUDGE_DENY,
                permission_mode="manual",   # no allowlist + manual → all tools deny
                timeout=timeout,
                thinking_tokens=(self.cfg.models.architect_thinking or None),
            )
        data = await self._call(
            self.cfg.models.reasoning,
            [{"role": "user", "content": prompt}],
            system=system,
            max_tokens=max_tokens,
        )
        return self._text(data)

    @staticmethod
    def _extract_json(text: str) -> dict | None:
        """Pull the first JSON object out of possibly-fenced model output."""
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None

    # ------------------------------------------------------------------ core

    async def _call(
        self,
        model: str,
        messages: list[dict],
        system: str = "",
        tools: list | None = None,
        tool_choice: dict | None = None,
        max_tokens: int = 1024,
    ) -> dict:
        if self.cc:
            # Already plain language and already actionable, so it doubles as
            # its own user-facing sentence rather than being flattened into
            # the generic configuration one.
            wrong_backend = (
                "This feature needs a raw API tool loop, which the Max-plan"
                " (claude-code) backend can't serve. Add API credits and set"
                ' models.backend to "api" in config.json to enable it.'
            )
            raise BrainError(wrong_backend, category="configuration",
                             sentence=wrong_backend)
        body: dict = {"model": model, "max_tokens": max_tokens, "messages": messages}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice

        r = await self._client.post(
            API,
            json=body,
            headers={
                "x-api-key": self.cfg.require_api_key(),
                "anthropic-version": VERSION,
            },
        )
        if r.status_code == 401:
            raise BrainError("Anthropic API key rejected (401) — key needs replacing.",
                             category="auth")
        if r.status_code == 429:
            raise BrainError("Rate limited by Anthropic API (429).", category="quota")
        r.raise_for_status()
        data = r.json()
        if self.usage:
            u = data.get("usage", {})
            self.usage.record(model, u.get("input_tokens", 0), u.get("output_tokens", 0))
        return data

    @staticmethod
    def _text(data: dict) -> str:
        return "".join(
            b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"
        ).strip()

    # --------------------------------------------------------------- routing

    def gate(self, text: str, attachments: list[str]) -> dict | None:
        """Deterministic pre-router. Returns {intent, params} or None."""
        t = text.strip()
        low = t.lower()
        if low.startswith("mac:"):
            # Full-autonomy device control — Ymir does the task on this Mac.
            return {"intent": "device", "params": {"command": t[4:].strip()}}
        if low.startswith("shop:"):
            return {"intent": "shopify_write", "params": {"command": t[5:].strip()}}
        if low.startswith("forget "):
            return {"intent": "memory_write",
                    "params": {"op": "forget", "text": t[len("forget "):].strip()}}
        for pfx in ("remember that ", "note that ", "remember "):
            if low.startswith(pfx):
                return {"intent": "memory_write",
                        "params": {"op": "save", "text": t[len(pfx):].strip()}}
        # Terse command aliases — exact whole-message matches, so the quick
        # Apple Watch / Shortcuts commands route instantly and deterministically
        # (no LLM round-trip, no ambiguity). Only fires on an exact short
        # command, never inside a natural sentence.
        alias = _ALIASES.get(low.rstrip(".!? "))
        if alias:
            return {"intent": alias, "params": {}}

        m = _URL_SOUNDCLOUD.search(t) or _URL_YOUTUBE.search(t)
        if m and len(t) <= len(m.group(0)) + 30:
            # bare link (maybe a couple words) → music import by default;
            # "rip"/"mp3" wording → file rip
            intent = "rip" if re.search(r"\b(rip|mp3|file)\b", low) else "music"
            return {"intent": intent, "params": {"url": m.group(0)}}
        return None

    async def route(
        self,
        text: str,
        attachments: list[str],
        catalog: list[dict],
        history: list[dict] | None = None,
    ) -> dict:
        """Classify a message against the plugin catalog.

        catalog: [{"intent": ..., "description": ...}, ...]
        Returns {"intent": str, "params": dict}.

        Three tiers, in order:
          1. the deterministic gate — free, and it wins in every mode;
          2. the optional LOCAL pre-tier (Ollama), off by default;
          3. Claude, which is what this has always been.
        With `local.enabled` false — the shipped default — steps 2 is skipped
        entirely and this method behaves exactly as it did before it existed.
        """
        gated = self.gate(text, attachments)
        if gated:
            return gated

        local = self.local
        if local is not None and local.enabled:
            mode = getattr(self.cfg.local, "mode", "shadow")
            if mode == "primary":
                out = await local.route(text, attachments, catalog, history)
                if out:
                    return out
                # No local answer → fall through to Claude. The worst case of
                # a dead/garbage local tier is exactly today's latency.
            elif mode == "shadow":
                return await self._route_shadow(text, attachments, catalog, history)
            # Any other value (a typo in config.json) degrades to Claude alone,
            # which is the safe direction.

        return await self._route_claude(text, attachments, catalog, history)

    async def _route_shadow(
        self,
        text: str,
        attachments: list[str],
        catalog: list[dict],
        history: list[dict] | None,
    ) -> dict:
        """Race the local model against Claude and return CLAUDE's answer.

        Claude takes 60-90s and the local call is bounded by its own timeout,
        so this costs no wall time — the local result is only ever a log line.
        Shadow mode exists to MEASURE the local model on real traffic before
        anyone trusts it; it must therefore change neither the result nor the
        latency, and a local failure must be invisible.
        """
        claude_task = self._route_claude(text, attachments, catalog, history)
        claude_out, local_pair = await asyncio.gather(
            claude_task,
            self._timed_local(text, attachments, catalog, history),
            return_exceptions=True,
        )
        if isinstance(claude_out, BaseException):
            raise claude_out  # Claude is authoritative — its failure is real
        if isinstance(local_pair, tuple):
            local_out, local_ms = local_pair
            if isinstance(local_out, dict):
                log_shadow(claude_out.get("intent", ""), local_out.get("intent", ""),
                           text, local_ms)
        return claude_out

    async def _timed_local(
        self,
        text: str,
        attachments: list[str],
        catalog: list[dict],
        history: list[dict] | None,
    ) -> tuple[dict | None, float]:
        """The local route plus ITS OWN elapsed ms.

        Timing the `gather` instead would record Claude's 60-90s under the name
        `local_ms` and make the report's latency percentiles meaningless.
        """
        t0 = time.monotonic()
        out = await self.local.route(text, attachments, catalog, history)
        return out, (time.monotonic() - t0) * 1000.0

    async def _route_claude(
        self,
        text: str,
        attachments: list[str],
        catalog: list[dict],
        history: list[dict] | None,
    ) -> dict:
        """The Claude routing call — the tier that has always been here.

        Extracted verbatim from `route()` so the normal path and shadow mode
        call one thing. Unchanged in behaviour: `_route_cc` on the Max-plan
        backend, the tool-use API path otherwise.
        """
        if self.cc:
            return await self._route_cc(text, attachments, catalog, history)

        # Fractal catalog (spec 2026-07-28): same single call, same output
        # contract — only the catalog TEXT is grouped into ~8 families so each
        # choice is a small choice. Falls back to the flat list by itself.
        lines = families.render_catalog(catalog)
        system = (
            "You route messages for Ymir, a personal assistant. Pick exactly one"
            " intent from the catalog. Use the conversation history to resolve"
            " references like 'that' or 'the last one'. If nothing fits, use"
            " 'chat'." + families.catalog_hint(lines) + "\n\nCatalog:\n" + lines
        )
        tool = {
            "name": "route",
            "description": "Choose the handler for this message.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "intent": {
                        "type": "string",
                        "enum": [c["intent"] for c in catalog] + ["chat"],
                    },
                    "params": {
                        "type": "object",
                        "description": "Arguments extracted from the message.",
                    },
                },
                "required": ["intent"],
            },
        }
        msgs = list(history or [])[-8:]
        content = text if not attachments else (
            text + "\n\n[attachments: " + ", ".join(attachments) + "]"
        )
        msgs.append({"role": "user", "content": content})

        data = await self._call(
            self.cfg.models.routing,
            msgs,
            system=system,
            tools=[tool],
            tool_choice={"type": "tool", "name": "route"},
            max_tokens=512,
        )
        for block in data.get("content", []):
            if block.get("type") == "tool_use":
                inp = block.get("input", {})
                return {
                    "intent": inp.get("intent", "chat"),
                    "params": inp.get("params") or {},
                }
        return {"intent": "chat", "params": {}}

    async def _route_cc(
        self, text: str, attachments: list[str], catalog: list[dict],
        history: list[dict] | None,
    ) -> dict:
        # Fractal catalog (spec 2026-07-28): still exactly ONE claude call per
        # message — the family table only restructures the prompt text. On a
        # missing/malformed table `render_catalog` degrades to the flat list
        # and `catalog_hint` returns "", which is the pre-fractal prompt.
        lines = families.render_catalog(catalog)
        hist = "\n".join(
            f"{m['role']}: {str(m['content'])[:200]}" for m in (history or [])[-6:]
        )
        prompt = (
            "You route messages for Ymir, a personal assistant. Pick exactly one"
            " intent from the catalog; if nothing fits use \"chat\". Use the"
            " history to resolve references."
            + families.catalog_hint(lines)
            + " Reply with ONLY a JSON object:"
            ' {"intent": "...", "params": {...extracted args...}}\n\n'
            f"Catalog:\n{lines}\n\nRecent history:\n{hist}\n\n"
            f"Message: {text}"
            + (f"\n[attachments: {', '.join(attachments)}]" if attachments else "")
        )
        out = await self._cc(prompt, model=self.cfg.models.routing, timeout=120,
                             thinking=False)
        parsed = self._extract_json(out) or {}
        intent = parsed.get("intent", "chat")
        if intent not in {c["intent"] for c in catalog} | {"chat"}:
            intent = "chat"
        return {"intent": intent, "params": parsed.get("params") or {}}

    # ------------------------------------------------------------------ chat

    async def chat(
        self,
        text: str,
        history: list[dict] | None = None,
        system: str = "",
        max_tokens: int = 2048,
        chat_id: str | None = None,
        intent: str = "",
    ) -> str:
        base = _CHAT_BASE
        # The caller's system text (plugin persona, skill content, …) is kept
        # verbatim and composed after the memory blocks.
        system = self._with_facts(system or base, chat_id, query=text, intent=intent)
        if self.cc:
            hist = "\n".join(
                f"{m['role']}: {str(m['content'])[:400]}"
                for m in (history or [])[-12:]
            )
            prompt = (f"Conversation so far:\n{hist}\n\nuser: {text}" if hist else text)
            out = await self._cc(
                prompt,
                system=(system or base),
                model=self.cfg.models.reasoning,
                # User-driven chat pairs native Read (unconfined over $HOME) with
                # browsing — so it must browse via WebSearch (curated results, no
                # model-chosen URL) and NEVER WebFetch. Read + agent-chosen
                # outbound GET is the lethal trifecta; _AGENT_DENY closes it.
                # Shell/writes go through device/devjob only.
                allowed_tools=["Read", "Glob", "Grep", "WebSearch"],
                disallowed_tools=_AGENT_DENY,
                permission_mode="manual",
            )
            return out or "(no reply)"
        msgs = list(history or [])[-16:]
        msgs.append({"role": "user", "content": text})
        data = await self._call(
            self.cfg.models.reasoning,
            msgs,
            system=(system or base),
            max_tokens=max_tokens,
        )
        return self._text(data) or "(no reply)"
