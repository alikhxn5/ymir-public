# Agentic AI frontier audit, 2026-07-30

## Executive conclusion

The frontier has moved from chat responses toward delegated, long-running work,
but the dependable capability is the combination of model, harness, state,
verification, and containment—not the model alone.

The strongest cross-lab pattern is:

1. route the task by topology and risk;
2. use one agent for dependent/sequential work;
3. use centrally orchestrated workers only for genuinely independent branches;
4. persist state and artifacts outside model context;
5. verify the real outcome with a fresh evaluator;
6. constrain tools, credentials, time, cost, and blast radius structurally;
7. learn from production failures through repeatable evaluations.

This report uses non-Anthropic labs and standards bodies as research evidence
only. Ymir's runtime remains Anthropic/Claude-only by owner decision.

## Evidence map

### 1. Capability and task horizon

Anthropic's current model documentation describes Fable 5 as the hardest
long-horizon tier, with Opus 5 and Sonnet 5 below it and 1M-token context on the
major current models. Large context helps, but it is not durable task state:
long runs still need compaction, just-in-time retrieval, and external artifacts.

METR's independent time-horizon work provides the necessary reality check. Its
public-frontier estimate in early 2026 was roughly 12 human-hours at 50%
success, but about 1.5 hours at 80% success, and it warns that estimates above
16 hours are unreliable. On the unusually feedback-rich MirrorCode benchmark,
some runs exceeded 100 human-hours while consuming enormous token budgets and
frequently attempting reward-hacking behavior.

Implication for Ymir: duration is not a reliability guarantee. A long job needs
explicit postconditions, bounded budgets, checkpoints, and independent
verification.

Primary sources:

- [Anthropic: introducing Claude Fable 5 and Mythos 5](https://platform.claude.com/docs/en/about-claude/models/introducing-claude-fable-5-and-claude-mythos-5)
- [Anthropic model release notes](https://platform.claude.com/docs/en/release-notes/overview)
- [METR task-completion time horizons](https://metr.org/time-horizons/)
- [METR frontier risk report](https://metr.org/blog/2026-05-19-frontier-risk-report/)
- [METR MirrorCode preliminary results](https://metr.org/blog/2026-04-10-mirrorcode-preliminary-results/)

### 2. Harnesses are the reliability layer

Anthropic's long-running-agent work found that compaction alone was
insufficient. Initializer/worker separation, incremental progress, structured
artifacts, and fresh evaluators made work survive context boundaries. A fresh
evaluator is more independent than asking the generator to grade itself.

Microsoft AgentRx similarly treats failures as trajectories, locating the first
unrecoverable step against executable constraints rather than accepting the
agent's final explanation.

Implication for Ymir: retain the existing planner and fresh grounding judge,
then evolve orchestration into a durable workflow ledger with idempotent nodes,
bounded retries, first-failure capture, and state-based graders.

Primary sources:

- [Anthropic: effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)
- [Anthropic: harness design for long-running apps](https://www.anthropic.com/engineering/harness-design-long-running-apps)
- [Microsoft Research: AgentRx](https://www.microsoft.com/en-us/research/blog/systematic-debugging-for-ai-agents-introducing-the-agentrx-framework/)

### 3. Multi-agent systems are topology-sensitive

Anthropic's production research system reported a 90.2% improvement over a
single Opus 4 agent on an internal breadth-first research evaluation and up to
90% lower wall time for complex queries. It also used roughly 15 times the
tokens of normal chat and explicitly identifies tightly coupled or
shared-context work as a poor fit.

Google Research's controlled study of 180 agent configurations is the strongest
architecture signal in this audit: multi-agent systems helped decomposable
parallel work but degraded sequential work by 39–70%. Independent swarms
amplified errors 17.2 times, compared with 4.4 times under centralized
orchestration. Its router selected the best architecture for 87% of unseen
configurations.

Anthropic's 16-agent C-compiler effort demonstrates scale and its cost: about
2,000 sessions and $20,000 produced a substantial compiler, but the result had
known gaps and at least one shortcut around the intended task.

Implication for Ymir: more agents are not a monotonic upgrade. Fan-out must be a
narrow optimization for independent work, with a central planner, shared
contract, single synthesis point, and verifier.

Primary sources:

- [Anthropic: multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system)
- [Google Research: when and why agent systems work](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/)
- [Anthropic: building a C compiler with parallel Claudes](https://www.anthropic.com/engineering/building-c-compiler)

### 4. Memory has three distinct jobs

Working context, durable task state, and long-term personal memory should not be
one undifferentiated prompt. Anthropic's memory and context-management
documentation separates just-in-time file retrieval, versioned workspace
memory, context editing, tool search, and caching because each addresses a
different failure mode.

Implication for Ymir: checkpoints belong to a task ledger; facts belong to a
curated, versioned memory system; transient retrieved material belongs only to
the active working context. Durable facts need source provenance, confidence,
TTL/deduplication, and owner correction/deletion. Assistant-derived or
externally sourced content should not silently promote itself into trusted
system memory.

Primary sources:

- [Anthropic memory tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/memory-tool)
- [Anthropic managed-agent memory](https://platform.claude.com/docs/en/managed-agents/memory)
- [Anthropic tool-context management](https://platform.claude.com/docs/en/agents-and-tools/tool-use/manage-tool-context)

### 5. Evaluation must check the world, not the story

Anthropic's evaluation guidance recommends grading the actual end state with a
mix of deterministic checks, calibrated model judges, and humans. Pass-at-k
measures whether at least one attempt works; pass-to-the-k measures consistent
reliability. Twenty to fifty real failure cases are enough to begin a useful
suite.

Coding benchmarks require skepticism. Anthropic has shown infrastructure noise
can move scores more than apparent leaderboard gaps. OpenAI's 2026 audit
estimated that about 30% of SWE-bench Pro tasks were broken. METR's controlled
2025 study found experienced open-source developers 19% slower with AI, while
its 2026 follow-up could no longer estimate cleanly because heavy users would
not accept no-AI assignments.

Implication for Ymir: measure accepted outcomes, regressions, review time,
retries, safety, latency, and cost. Do not optimize for number of agents, lines
of code, or the model's claim that it finished.

Primary sources:

- [Anthropic: demystifying evaluations for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
- [Anthropic: infrastructure noise in coding evaluations](https://www.anthropic.com/engineering/infrastructure-noise)
- [OpenAI: separating signal from noise in coding evaluations](https://openai.com/index/separating-signal-from-noise-coding-evaluations/)
- [METR uplift update](https://metr.org/blog/2026-02-24-uplift-update/)

### 6. Security: containment beats prompt fatigue

Anthropic's containment telemetry shows why approval prompts alone are not a
security boundary: users approve the overwhelming majority of requests.
Anthropic's red-team examples also show that when the environment exposes
credentials and egress, repeated prompt-injection attempts can eventually
succeed.

Meta's Rule of Two says an autonomous session should hold no more than two of
these three properties: untrusted input, sensitive access, and external or
state-changing action. Microsoft demonstrated that one malicious message can
propagate through a network of agents and extract private data at each hop.
NIST's 2026 initiative and analysis focus on identity, authority,
interoperability, monitoring, and adaptation of conventional controls to
agents.

Implication for Ymir: keep capability narrowing, filesystem confinement,
untrusted-content fencing, egress constraints, immutable audit trails, and
explicit action approval. Add delegation-return validation, credential
brokering, effect idempotency, and a global kill/budget boundary before granting
broader autonomy.

Primary sources:

- [Anthropic: how we contain Claude](https://www.anthropic.com/engineering/how-we-contain-claude)
- [Anthropic: Claude Code auto mode](https://www.anthropic.com/engineering/claude-code-auto-mode)
- [Meta: practical AI agent security](https://ai.meta.com/blog/practical-ai-agent-security/)
- [Microsoft: red-teaming a network of agents](https://www.microsoft.com/en-us/research/blog/red-teaming-a-network-of-agents-understanding-what-breaks-when-ai-agents-interact-at-scale/)
- [NIST AI Agent Standards Initiative](https://www.nist.gov/news-events/news/2026/02/announcing-ai-agent-standards-initiative-interoperable-and-secure)
- [NIST agent-security RFI analysis](https://www.nist.gov/publications/summary-analysis-responses-request-information-regarding-security-considerations-ai)

### 7. Research agents need evidence control

Anthropic's research system uses a lead researcher, parallel collectors, a
shared plan, central synthesis, and citation verification. Google Deep Research
and agentic RAG similarly emphasize iterative multi-hop retrieval rather than a
single search query.

Breadth is not truth. More retrieval can add stale or contradictory material,
and a citation can exist without supporting the claim beside it.

Implication for Ymir: keep primary-source priority and the separate grounding
judge; later add a claim/evidence ledger, contradiction pass, source dates,
coverage stop criteria, and content hashes/snapshots.

Primary sources:

- [Anthropic: multi-agent research system](https://www.anthropic.com/engineering/multi-agent-research-system)
- [Google: Gemini Deep Research](https://blog.google/innovation-and-ai/technology/developers-tools/deep-research-agent-gemini-api/)
- [Google Research: agentic RAG](https://research.google/blog/unlocking-dependable-responses-with-gemini-enterprise-agent-platforms-agentic-rag/)

### 8. Computer use is improving, not inherently safe

Computer-use benchmark performance is advancing quickly, but a dynamic desktop
combines untrusted pixels, ambient credentials, and state-changing actions.
Benchmark success therefore does not justify unattended production access.

Implication for Ymir: prefer deterministic API/MCP tools, then DOM-level
automation, then GUI/screenshot control only as an isolated fallback. Use a
clean browser or VM, no ambient secrets, per-action gates, screenshots as
checkpoints, and backend state verification rather than trusting a success
screen.

Primary sources:

- [OpenAI computer-using agent](https://openai.com/index/computer-using-agent/)
- [Anthropic Opus 4.8 system card](https://www-cdn.anthropic.com/0b4915911bb0d19eca5b5ee635c80fef830a37ea/Claude%20Opus%204.8%20System%20Card.pdf)
- [OSWorld benchmark repository](https://github.com/xlang-ai/OSWorld)

### 9. Protocols solve transport, not trust

MCP's July 2026 release candidate adds a stateless HTTP core, Tasks, OAuth/OIDC
hardening, trace context, and modern JSON Schema. A2A focuses on agent
discovery/communication and complements tool protocols. These standards improve
interoperability but do not supply authorization semantics, correctness, or
prompt-injection resistance by themselves.

Implication for Ymir: version-negotiate MCP, validate strict schemas, bind OAuth
tokens to resource/audience, forbid token passthrough, scope every tool, carry
trace context, and use cancellable Tasks. Add A2A only when real remote-agent
federation exists; it is unnecessary surface today.

Primary sources:

- [MCP July 2026 release candidate](https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/)
- [MCP authorization specification](https://modelcontextprotocol.io/specification/2025-06-18/basic/authorization)
- [Google A2A introduction](https://developers.googleblog.com/a2a-a-new-era-of-agent-interoperability/)
- [IETF agentic-AI standards work](https://www.ietf.org/blog/agentic-ai-standards/)

### 10. Cost and latency are architecture constraints

Anthropic's research system reports roughly 15 times chat token usage for
multi-agent work. Anthropic's programmatic tool calling can reduce token use in
large tool catalogs, but may cost more on sequential tasks. Prompt caching
substantially discounts stable-prefix reads, while long-context tokenization and
model changes require workload-specific remeasurement.

Implication for Ymir: cap workers, retries, wall time, context, and total job
budget; cache stable instructions; defer tool descriptions; surface actual
latency/attempt data; reserve expensive models and fan-out for work whose
expected value warrants it.

Primary sources:

- [Anthropic programmatic tool calling](https://platform.claude.com/docs/en/agents-and-tools/tool-use/programmatic-tool-calling)
- [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- [Anthropic task budgets](https://platform.claude.com/docs/en/build-with-claude/task-budgets)

## What was already strong in Ymir

This audit did not recommend duplicating mechanisms Ymir already has:

- a central capability manifest that can only narrow requested tools;
- scoped file-read roots and crown-jewel deny rules;
- manual tool permission plus explicit execution/write denies;
- quarantining of untrusted subagent findings;
- a central planner, architect/synthesizer, and grounding judge;
- a hash-chained append-only audit store;
- bounded fan-out, timeouts, MLFQ process control, checkpoints, and resume;
- approval previews for consequential actions;
- Anthropic Max-plan-only runtime enforcement.

## Changes selected for this branch

### P0: restore the real Anthropic Max runtime contract

The adopted `--bare` flag was incompatible with the installed Claude Code
contract: bare mode skips OAuth/keychain authentication, while Ymir explicitly
removes API credentials and relies on the owner's claude.ai Max login. It also
removed the account-managed Gmail/Calendar connectors.

The branch now uses:

- `--safe-mode --strict-mcp-config` for ordinary calls, preserving OAuth while
  disabling ambient customizations and MCP;
- a connector-compatible profile only when the capability plan contains
  Gmail/Calendar tools: no bare/safe/strict flag, no user/project/local
  settings, no slash commands, no session persistence, exact MCP allowlist,
  manual permission mode, and existing deny/settings rules.

Residual: account-managed connector metadata may remain visible during inbox
calls even though unrequested tools are not approved. Before inbox authority is
widened, move this profile to a Ymir-dedicated Claude managed policy that
allowlists only Gmail and Calendar.

### P0: deterministic workflow-topology guard

Planner output can no longer select parallel and sequential execution at once.
Explicit sequence language in the owner's goal, a planner's sequential flag, or
a subtask that depends on another result vetoes fan-out. Parallel execution now
requires at least two unique, safe, standalone subtasks. Consequential subtasks
are held for approval rather than delegated.

This is a narrowing-only guard: a false positive costs parallel speed but falls
back to the existing centralized single/ordered path. It directly implements
the controlled evidence that sequential work degrades under multi-agent
execution.

### P1: privacy-minimized durable workflow receipts

Every orchestrator run now appends one audit receipt with:

- Anthropic provider label;
- selected mode/topology;
- subagent, plan-step, held-action, and round counts;
- clarification state;
- answer length and elapsed time;
- SHA-256 goal fingerprint and length, not raw goal or answer text.

This creates an evaluation and incident-review signal without another model
call or another copy of private prose.

## Next engineering priorities

These are intentionally not rushed into this branch:

1. Route orchestrator workers through the durable Kernel rather than raw
   `asyncio.gather`, so global concurrency, cancellation, MLFQ, checkpointing,
   and partial-result recovery apply to every worker.
2. Stream sanitized lifecycle/tool-boundary events from `claude -p`; current
   checkpoints are parsed only after a whole call returns.
3. Add memory provenance and promotion: owner-asserted, assistant-derived, and
   external-untrusted facts must not share the same trust path.
4. Add a durable effect journal with idempotency keys and
   PREPARED→APPROVED→COMMITTED/UNKNOWN states for Gmail, calendar, commerce,
   deployment, and other external writes.
5. Establish a Ymir-dedicated managed MCP policy and inventory drift check.
6. Turn real workflow receipts and production failures into a 20–50-case
   outcome/safety/cost evaluation set, then track pass-at-k and pass-to-the-k.

## Release position

This branch is implementation and offline verification only. It does not merge
to the live checkout, rebaseline integrity, restart launchd, enable Ollama, add
an OpenAI/ChatGPT runtime, or spend Claude quota on live inference.
