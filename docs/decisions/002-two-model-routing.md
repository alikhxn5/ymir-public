# 002. Two-model routing: a small model routes, a big model reasons

Status: accepted 2026-07 (documented 2026-08-13)

## Context

Every inbound message needs two different kinds of intelligence: "which
plugin is this for" (cheap, frequent) and "produce the answer" (expensive,
rarer). Ymir is Max-plan only (ADR 003), so each model call costs 60-90
seconds of wall time and shared quota. The bar set in ROADMAP.md: zero
extra model calls on the common path.

## Decision

- Routing: `claude-haiku-4-5` classifies each message against the live
  plugin catalog (intents plus each plugin's one-line description).
- Reasoning: `claude-opus-4-8` with a 10k thinking-token budget handles
  the routed work.
- Context injection (playbooks, lessons) is selected by deterministic
  keyword and tag scoring in Python. No model call decides what context
  to load.
- Model failures map to per-category sentences for the owner, so a
  routing failure and a reasoning failure read differently and say what
  to do next.

## Tradeoffs accepted

- The router can misclassify; a wrong route burns a 60-90s reasoning
  call. The one-line plugin descriptions carry the mitigation load, so
  they are written as discriminators, never as marketing.
- Two tiers add latency versus a single big-model call, and save quota
  the other 90% of the time.
- Deterministic injection can miss context an LLM selector would catch.
  Accepted: a design that adds a call per message has failed by
  definition here.

## Revisit when

The local Ollama tier is enabled (PC migration) and routing can become
free, or per-call latency on Max drops enough to collapse the tiers.
