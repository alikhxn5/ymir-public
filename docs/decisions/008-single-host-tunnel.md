# 008. Single host, tailnet for the owner, tunnel for guests

Status: accepted 2026-07 (documented 2026-08-13)

## Context

A personal AI's entire working set (conversation memory, facts, plugin
state) is a rounding error against modern RAM. Hardware outgrew most
workloads years ago; a one-user system has no scale-out case. The real
question is exposure: what is reachable from where.

## Decision

Everything runs on one Mac. Three exposure rings:

1. Loopback: both web apps bind loopback; nothing listens on LAN.
2. Owner ring: the owner reaches :8787 over the tailnet only.
3. Public ring: a Cloudflare tunnel forwards ONLY the guest app's port
   (ADR 007). No inbound firewall holes, no port forwarding.

The second Mac observes (offbox watcher, ADR 006) and can host the whole
system when the primary is down, and never serves both at once.

## Tradeoffs accepted

- Host down means total outage. Lived on 2026-08-05 when the Studio went
  dark; the tunnel and daemon moved to the MacBook.
- FileVault plus no auto-login means any unattended reboot strands the
  host at the login window with no remote path. Known, accepted, and
  documented; recovery is physical.
- Host migration is manual, and the repo now lives on three mains
  (MacBook, Studio, GitHub) that drift silently. Operational rule: check
  all three before branch work. Automation for drift visibility is a
  roadmap item, not a claimed capability.
- No CDN/failover story for guests during a host outage beyond the
  studio-down dead-man page.

## Revisit when

A real second-host serving need appears (then the answer is still
active/passive with explicit state handoff, never a distributed system),
or the PC migration changes the host OS.
