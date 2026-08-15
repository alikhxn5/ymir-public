# 006. External watchdog with honest alerting

Status: accepted 2026-07, honest-alerting rework 2026-08-10 (documented 2026-08-13)

## Context

The daemon can die in ways it cannot self-report. The canonical case: a
Python upgrade swaps the interpreter, the path-pinned FDA grant stops
applying, launchd happily relaunches the daemon, and the iMessage poll
wedges silently. launchd KeepAlive only covers a process that EXITS; a
hung loop stays down forever. An early watchdog draft would have
restart-looped a healthy daemon, which taught us that the monitor needs
the same rigor as the daemon.

## Decision

Three layers, each watching a blind spot of the previous one:

1. **watchdog.sh** (launchd, every 5 min, same box): three signals:
   `.heartbeat` mtime, web port answering, FDA canary (read-only sqlite
   query against chat.db). Heartbeat/web trouble gets `launchctl
   kickstart -k` self-heal first; the owner is paged only if the restart
   did not help. The FDA canary is alert-only, because a restart cannot
   fix a revoked TCC grant.
2. **selfmonitor plugin** (inside the daemon) watches the watchdog back:
   liveness stamp plus `launchctl print` of its label. Every watchdog
   run, healthy or not, writes a stamp, so log silence is
   distinguishable from death.
3. **offbox_watch.sh** (the other Mac, every 5 min) judges the host from
   outside: SSH plus the public endpoints. Everything else runs ON the
   box it watches, so a powered-off host produces total silence by
   design; this is the only layer that survives that.

Alert integrity rules: debounce stamps buy silence ONLY after a confirmed
delivery ("<epoch> delivered"); a bare epoch proves nothing. Recovery
always sends a one-shot all-clear, so an outage never ends ambiguously.

## Tradeoffs accepted

- Three moving pieces to keep honest, plus their plists.
- Known, documented gaps: both alert paths ride the same Apple ID
  Messages channel; the MacBook sleeps; the offbox venv's Automation
  grant is unverified. See ASSUMPTIONS.md; a genuinely independent
  second channel does not exist yet and is not claimed.

## Revisit when

An independent alert channel (non-Messages) exists, or the Studio
returns and the layer topology changes.
