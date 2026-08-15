# 003. Max-plan-only backend via headless `claude -p`

Status: accepted 2026-07, provider boundary 2026-07-30 (documented 2026-08-13)

## Context

Ymir needs frontier-model calls all day. Paying per-token API rates for an
always-on personal daemon is real money; the owner already pays for a
Claude Max subscription with a keychain login on this machine.

## Decision

The brain reaches Claude ONLY through the headless `claude -p` CLI,
authenticated by the Claude Code keychain login. `config.load()` hard-locks
`models.backend = "claude-code"` regardless of what config.json says.
`ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are stripped from every CLI
subprocess so no path can silently switch to paid API.

Provider boundary (owner decision 2026-07-30): no OpenAI or ChatGPT
backend, client, connector, fallback, or dependency. The optional local
Ollama routing tier stays disabled until the owner changes the decision.

## Why

- Zero marginal cost: the subscription is already paid.
- No API key exists to leak; auth lives in the keychain.
- The CLI brings the full Claude Code toolchain, which ADR 004 then locks
  down deliberately.

## Tradeoffs accepted

- Each call costs 60-90 seconds of wall time. The whole architecture
  bends around this (ADR 002, the zero-extra-calls bar).
- Ymir's calls share quota with the owner's own Claude usage. Live-testing
  plugins spends real quota, so tests prefer offline paths.
- Plugins must use `ctx.brain.chat` / `ctx.brain.agent`; the raw API tool
  loop raises on this backend.
- Version coupling to the CLI. Known trap: `--bare` in CLI 2.1.220
  disables keychain OAuth reads and must never appear in a Ymir profile.

## Revisit when

The PC migration lands a local model good enough for the routing tier, or
subscription terms change.
