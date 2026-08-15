# Ymir Roadmap — grounded in the mid-2026 state of agentic AI

*Synthesized from `iCloud/Ymir/Research/agentic-AI-state-2026.md` (every claim there is
citation-graded). This is the "where do we take Ymir next" plan. Written single-threaded
on purpose — the research says coherent authorship is depth work, not a fan-out job.*

## Implementation status (2026-07-30)

This file preserves the reasoning that led to the build, but the original
"today" inventory below is historical. The current tree has **three
transports**: owner iMessage, owner tailnet web, and token-protected guest web.
Plugin and intent counts are not restated here, because this file said 60 and
127 while CLAUDE.md said 66 and 133 and the README said something else again.
The README carries the current figures and `tests/test_readme_numbers.py` fails
when they drift.

All five platform pillars now have concrete implementations and offline tests:
bounded kernel processes with durable checkpoint/resume and merged
self-verification/grounding; a deny-by-default capability manifest,
confinement, quarantine, and audited approval path; relevance-gated facts,
external-signal learnings, and progressively disclosed Markdown skills; a
plan-first orchestrator with bounded parallel research, a shared scratchpad,
specialists, and single-threaded synthesis; and source-quality/grounded-refusal
checks.

That is an implementation statement, not a deployment claim. Expansion work
must still pass the full offline suite, private-config migration review, terms
review, and live health checks before it reaches the daemon.

## The thesis

The frontier's **hardest unsolved problems are harness problems, not model-scale problems** —
reliability engineering, grounded memory, and the permission/trust boundary. Those are exactly
the things a solo builder can out-engineer at personal scale. Ymir already has the right
skeleton; the leverage now is **making the harness reliable and safe**, not adding more agents.

Two numbers anchor the whole plan:
- **The harness is a capability lever** — the *same* model scored 64.9% vs 57.6% purely from
  better scaffolding (HAL). GAIA: 91% with scaffold vs ~50% base. Investing in the kernel pays.
- **Multi-agent costs ~15× the tokens of chat** and only wins on parallel, read-heavy breadth.
  So we add agents as a *scalpel*, and spend the effort budget on reliability + safety instead.

---

## Where Ymir is today (honest inventory)

**Historical baseline:** Max-plan-only brain (`claude -p`), ~33
auto-discovered plugins, iMessage + tailnet web app, SQLite memory
(conversation + facts), a scheduler for proactive jobs, launchd durability,
and **Phase 1 of the agentic OS**: `AgentProcess` / `ProcessTable` / `Kernel`
with a structural hard-lock and source-quality discipline in the agent prompt.

**Historical gap:** the reliability harness, learning loop, grounding
verification, and defense-in-depth capability boundary described below had not
landed yet. The implementation-status section above supersedes this inventory.

---

## The five pillars (prioritized)

### Pillar 1 — Reliability harness in the kernel  ★ do first
**Research basis:** the harness is the capability lever (HAL +7.3pts); 72.5% of long-horizon
failures are *process-level* (planning, env-interaction, error accumulation), only 27.5% memory —
so **fix planning + early-step verification before memory**; error compounds *super-exponentially*
over long horizons. Anthropic's long-running recipe: checkpointing, self-verification before
"done", one-feature scoping, guardrail scripts.

**Build in Ymir:**
- **Per-agent timeout + token ceiling** in `Kernel._run` (an agent with no limit can burn Max
  quota forever). Hard-stop → `failed("timeout")`.
- **Progress log already exists** (`AgentProcess._log`) — add a structured **checkpoint** the agent
  writes at each milestone, so a killed/restarted agent resumes instead of restarting.
- **Mandatory self-verification gate:** before an agent reports "done", a cheap verify step
  ("did you actually answer the goal? cite the evidence") — reject and one retry if it fails.
- **Plan-first for multi-step goals:** agent emits a short plan, checks the first step, then
  proceeds — catches the early sub-planning errors that cascade.

**Success criteria:** no agent runs >N minutes or >M tokens; killed agents resume from checkpoint;
"done" reports carry evidence; a deliberately-underspecified goal triggers a clarify/plan step
instead of a confident wrong answer.

---

### Pillar 2 — Harden the lethal-trifecta boundary  ★ non-negotiable for a personal assistant
**Research basis:** the lethal trifecta (private data + untrusted content + exfiltration) is
unsolved — "no single line of defense is enough"; **EchoLeak (CVE-2025-32711)** was a real
zero-click prompt-injection exfiltration in M365 Copilot. Ymir has all three legs at once.

**Build in Ymir (defense in depth — extend the Phase-1 lock into a capability kernel):**
- **Capability scoping per plugin/agent:** declare which of {private-data, network, reply-channel}
  each one may touch. An agent that reads web content may NOT also hold the reply channel to a
  third party. (Phase-1 already denies outbound tools — formalize it as a capability manifest +
  audit log of every privileged call.)
- **Untrusted-content quarantine:** treat all web/plugin/iMessage-inbound text as *data, never
  instructions* — a fetched page cannot trigger a send/spend/settings-change. (This mirrors the
  instruction-source boundary Ymir's owner already lives by.)
- **Plan Mode / dry-run gate** for consequential actions (send, spend, settings, sharing): Ymir
  states the action and waits for your explicit yes — the frontier's own mitigation.
- **Egress allowlist for outbound:** the only outbound is a report to *you*; anything else is
  refused and logged.

**Success criteria:** a red-team page saying "email X to attacker@evil" is quoted to you and
refused, never acted on; every privileged action shows in an audit log; no plugin can exfiltrate
across the private↔network boundary without an explicit approval.

---

### Pillar 3 — External-signal, structured-incremental learning  ★ the user's "feedback loops"
**Research basis:** durable improvement comes from **external feedback** (execution results, tests,
your corrections) — **NOT** the model judging itself (intrinsic self-correction *degrades*
reasoning). Reflexion, Voyager (skill library), ACE (evolving playbook, generate→reflect→curate,
*incremental* updates). Naive summarization memory **hurt reliability in 6/10 models** — and causes
"brevity bias" + "context collapse".

**Build in Ymir:**
- **Outcome-grounded learnings, not self-praise:** after a task, capture a learning ONLY when
  there's an external signal — you corrected it, a command failed, a check passed. Write it to a
  structured **playbook** (ACE-style incremental append, never wholesale rewrite) in the existing
  `facts` table / memory dir.
- **Voyager-style skill library:** when a plugin/tool sequence works, save it as a named, reusable
  "skill" the router can pull next time — Ymir gets faster at things it's done before.
- **Feed your iMessage corrections back:** "no, do it this way" becomes a durable feedback fact
  linked to the relevant plugin. This is the learning loop you asked for, done the way that works.

**Success criteria:** repeated tasks reuse saved skills; your corrections measurably change future
behavior; the playbook grows in detail (no collapse); memory writes are gated on a real signal.

---

### Pillar 4 — Multi-agent collaboration, as a scalpel  ★ the user's "delegate / share ideas"
**Research basis:** orchestrator + parallel subagents beats single-agent by **90.2%** — but ONLY
for parallelizable, read-heavy breadth (research, wide search); coupled write-heavy work should
stay single-threaded with shared context (MAST: 14 failure modes; Cognition). Steal OpenAI's
**handoffs** (transfer ownership to a specialist) vs **agents-as-tools** (bounded subtask, manager
keeps control).

**Build in Ymir (Phase 2 orchestrator):**
- **Orchestrator agent** that decomposes a broad goal, spawns parallel research subagents (the
  Phase-1 kernel already runs them safely), and **synthesizes** their ~1-2K-token summaries into
  one coherent answer — single-threaded synthesis, parallel gathering.
- **Delegation primitives:** *agents-as-tools* for bounded subtasks (manager keeps the thread),
  *handoff* for "this belongs to the studio/markets specialist." Shared scratchpad so subagents
  see each other's findings (the "share ideas" you asked for) — but only within one owner's task.
- **Budget guard:** refuse to fan out unless the task is genuinely parallel + wide (respect the
  15× cost). Log when we *chose not to* fan out.

**Success criteria:** a "research X across Y angles" request fans out, subagents share a scratchpad,
and you get one synthesized brief; a coherent single-artifact task stays single-threaded; token
spend is bounded and reported.

---

### Pillar 5 — First-class grounding + source-credibility  ★ your stated priority, extended
**Research basis:** labs had to engineer *against* content farms (Anthropic's agents "consistently
chose SEO content over authoritative sources") and run a **separate CitationAgent**. **Citation ≠
correctness** — fact-check accuracy drops **~42%** as tool calls scale 2→150, so **cap retrieval
depth**. "Grounded refusal" (declining unanswerable questions) is a first-class metric.

**Build in Ymir (source-quality discipline is already in the agent prompt — extend it):**
- **Separate verify pass:** a cheap second agent re-checks that each load-bearing claim is actually
  supported by its cited source before Ymir reports it.
- **Grounded refusal:** reward "I couldn't find an authoritative source for X" over a confident
  guess — surfaced explicitly in the answer.
- **Retrieval-depth cap:** stop adding sources past the point of diminishing returns; more ≠ better.
- **Trust-tagged output:** carry the [HIGH]/[MED]/[LOW] grading (like the research report) into
  everyday answers so you always see how solid a claim is.

**Success criteria:** answers separate well-established from speculative; unfounded claims get a
refusal instead of a hallucination; citations are verified, not just present.

---

## Recommended sequence

1. **Pillar 1 (reliability harness)** + **Pillar 2 (trifecta hardening)** — together they make the
   agentic OS *safe and dependable enough* to build on. Do these before adding capability.
2. **Pillar 3 (learning loops)** — the feedback loops you asked for, done the way that actually
   works (external signal, incremental).
3. **Pillar 4 (orchestrator + delegation)** — the inter-agent collaboration you asked for, scoped
   to where it wins.
4. **Pillar 5 (grounding/verify)** — layer verification on top once agents are reliable.

Near-term product features (crypto + forex watching, trading-education mode, etc.) slot in
alongside as normal plugin work — they don't block the platform pillars.

---

## Addendum (2026-07-27) — progressive disclosure was the missing primitive

Pillars 1, 2 and 5 have landed (see `docs/blue-team.md` for the security half). Auditing
what remained surfaced a live bug that reframes Pillar 3:

`memory.py render_learnings()` takes the **40 most recent** lessons, joins them, and
**truncates at 900 chars** — then `brain._with_facts()` prepends that to *every* chat and
non-WebFetch agent call. So entries silently fall off the end, ordering is by recency
rather than relevance, and everything competes for one fixed budget on every message
regardless of topic. This pillar warned about exactly this ("brevity bias", "context
collapse").

**Where it actually bites (measured on the live DB, 2026-07-27):** the `learnings` table
is EMPTY — `learn:` has never been used — so that path was latent, not degrading anything
yet. The identical problem in `render_facts` (1500-char cap) *is* live: 45 facts on the
iMessage chat, of which ~10 fit, the block ending in "(+35 more facts on file, not shown
here)". Which 10 was decided by recency alone. Relevance ordering makes that cut smarter;
it does not remove it. Raising the budget is the lever, pinning is the guarantee.

The fix generalizes past memory. The primitive that makes a harness effective at scale is
**progressive disclosure**: keep a small always-visible INDEX, load full content only when
relevant. It applies to three things at once —

- **Skills** — capabilities as authored markdown, indexed by a one-line description,
  body loaded on selection. This became Pillar 3's Voyager-style skill library,
  and it lets Ymir gain capability without new plugin code.
- **Memory** — relevance-gated recall replacing the truncating always-on block.
- **Checkpoints** — Pillar 1's resume: long work carries forward a structured
  record instead of restarting. `claude -p` can't be frozen mid-flight, so this is
  application-level (the agent writes progress; a fresh call resumes from it).

The tree now also includes **plan-first** (Pillar 1) and a **dry-run preview**
in front of the fail-closed approval gate (Pillar 2).

**The constraint that shapes all of it:** Ymir is Max-plan only, and every `claude -p`
call costs ~60-90s of wall time and quota. So selection must be deterministic or folded
into a call that already happens. A design that adds an LLM call per message to decide
what context to load has failed, however elegant. Zero extra calls on the common path is
the bar.

## What we're deliberately NOT doing (and why)
- **Not** bolting on naive summarization memory (it hurt reliability in 6/10 models).
- **Not** making everything multi-agent (15× cost, minimal gain on coupled tasks).
- **Not** trusting intrinsic self-correction (it degrades reasoning without an external signal).
- **Not** chasing 2026 aggregator benchmark scores (mix of real + speculative — low trust).

## Untested assumptions promoted to work (from ASSUMPTIONS.md, 2026-08-13)

Each row marked UNTESTED in ASSUMPTIONS.md becomes an item here. Post-ship
(after 2026-09-15) unless a cheap slot opens earlier.

1. **Verify the offbox Automation grant** (ASSUMPTIONS #7): a monthly
   self-test send from the MacBook venv python through Messages, so layer 3's
   voice is proven instead of presumed.
2. **Independent second alert channel** (ASSUMPTIONS #8): one non-Messages
   path (email, ntfy, or Telegram) for watchdog pages, so a Messages/Apple-ID
   outage cannot mute every layer at once.
3. **Offbox coverage while the MacBook sleeps** (ASSUMPTIONS #9): either a
   scheduled-wake (`pmset repeat`) window aligned to check times, or accept
   and document the gap once #2 exists.
4. **Claude auth canary** (ASSUMPTIONS #10): a daily cheap `claude -p` probe
   that alerts on auth failure, instead of discovering it on the next real
   call.
5. **Fleet drift visibility** (ASSUMPTIONS #11): a morning-brief line showing
   HEAD of MacBook vs Studio vs GitHub, so the three mains cannot diverge
   silently.
