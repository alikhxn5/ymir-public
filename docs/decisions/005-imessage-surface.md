# 005. iMessage self-chat as the primary surface

Status: accepted 2026-06 (inherited from Jarvis, documented 2026-08-13)

## Context

The assistant needs a UI the owner already lives in, on every device,
with zero install and zero login. Apple offers no public API for
Messages; the pragmatic paths are reading `chat.db` directly and sending
through AppleScript.

## Decision

- Inbound: read-only polling of `chat.db` (Full Disk Access required),
  `attributedBody` decode, last-seen-rowid state, and a loop-prevention
  marker so Ymir never answers itself.
- Outbound: AppleScript send via `osascript` (Automation grant required).
- Both run in the thread pool so SQLite and osascript never block the
  event loop.
- The owner's channel is the self-chat; guests never touch this
  transport (ADR 007).

## Why

The self-chat is private, synced by Apple across the owner's devices, and
free. No app to build, ship, or secure for v1. The pattern was proven in
Jarvis before Ymir inherited it.

## Tradeoffs accepted

- `chat.db` is an undocumented schema. Apple can break the decode path in
  any macOS update. Mitigation: the end-to-end canary (send + verify)
  exercises the real path on a schedule.
- TCC fragility: the FDA and Automation grants pin to the exact
  interpreter path. A `brew upgrade python` silently breaks reading while
  launchd keeps the daemon "running". This exact failure shaped the
  watchdog (ADR 006).
- Polling adds seconds of latency; acceptable for a personal assistant.
- Everything couples to one Apple ID and to macOS. The PC migration will
  need a different primary surface.

## Revisit when

Ymir leaves macOS, or Apple breaks attributedBody in a way a decoder
update cannot absorb.
