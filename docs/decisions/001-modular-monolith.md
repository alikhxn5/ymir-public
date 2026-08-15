# 001. Modular monolith, on purpose

Status: accepted 2026-07 (documented 2026-08-13)

## Context

Ymir serves one user on one Mac. The tree holds ~80 plugin modules;
discovery reports 66 plugins and 133 intents at last count. The classic
framing "monolith vs microservices" is a false binary. The real axes are
design-time modularity and runtime modularity, and they can be chosen
independently.

## Decision

High design-time modularity, monolithic deployment. Every capability is a
`Plugin` subclass with its own `intents`, a one-line router description,
`async handle()`, and optional scheduler jobs. All of it runs as one
asyncio process under launchd, sharing one brain, one conversation memory,
and one config.

## Why

- One user and one box means zero horizontal-scale pressure. Runtime
  modularity (services, queues, service discovery) would import the
  inherent complexity of distributed systems and buy nothing.
- Shared in-process state is a feature here: every plugin sees the same
  memory and context without IPC.
- Deploy is `git pull` plus `launchctl kickstart`. One artifact, one log.

## Tradeoffs accepted

- One crash domain. A bad plugin can wedge the event loop. Mitigation:
  the external watchdog (ADR 006) detects a stale heartbeat and restarts.
- No per-plugin resource isolation or independent deploys.
- A restart cycles every capability at once.

## Revisit when

A second always-on host must serve the same brain concurrently, or a
plugin needs a runtime the daemon process cannot host.
