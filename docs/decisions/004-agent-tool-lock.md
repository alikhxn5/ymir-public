# 004. Agent tool lock: deny-by-default, allowlist is not a lock

Status: accepted 2026-07 (documented 2026-08-13)

## Context

Ymir spawns autonomous agent loops through `claude -p`. In headless mode,
`--allowedTools` is only an AUTO-APPROVE list. Tools missing from it fall
through to the CLI's default classifier, which still auto-runs "safe" Bash
commands. An allowlist alone locks nothing. An agent that reads untrusted
input (web content, guest text) while holding shell access and outbound
network is the lethal trifecta.

## Decision

`brain._cc` runs every `agent()` / `chat()` tool loop with:

- `--permission-mode manual` (deny by default), AND
- an explicit `--disallowedTools` deny list: `_EXEC_DENY` always blocks
  Bash/Write/Edit and friends; `_AGENT_DENY` adds WebFetch unless the
  caller explicitly allowlisted it.

Autonomous kernel agents run with read-only `SAFE_TOOLS`
(Read/Glob/Grep/WebSearch). No Bash and no WebFetch means they can neither
run shell nor shape an outbound request. Their only channel to the user is
the Kernel's report. Trusted plugin briefs (markets, worldbrief)
explicitly allowlist WebFetch and keep it.

`tests/test_tool_lock.py` guards all of this. Never route agent calls
around `brain.agent`.

Ordinary calls also run `--safe-mode --strict-mcp-config` with
slash commands and session persistence disabled, so ambient CLAUDE.md,
plugins, hooks, and MCP servers stay out of daemon calls.

## Tradeoffs accepted

- Agents are less capable: no self-serve shell, no ad-hoc fetching.
  Capability comes back one explicit allowlist decision at a time.
- Profile complexity concentrates in `brain._cc` (see churn audit).
- The inbox connector profile relaxes safe-mode for the account-managed
  Gmail/Calendar MCP tools. CLAUDE.md documents that exception, and it
  stays narrow until a managed allow-policy exists.

## Revisit when

The CLI ships a true first-class sandbox/deny primitive, or an agent
genuinely needs write access (then: worktree isolation, never a weakened
deny list).
