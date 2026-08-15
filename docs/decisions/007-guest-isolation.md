# 007. Guest isolation by construction

Status: accepted 2026-07 (documented 2026-08-13)

## Context

Invited guests (family) get a chat link to Ymir. Guest input is untrusted
by definition, and the owner's app carries agents, file serving, memory,
and remote control. A shared app with role checks would make every route
a potential privilege bug.

## Decision

Guests get a SEPARATE loopback FastAPI app. The Cloudflare tunnel points
at that port only; the owner's app on :8787 is never publicly reachable.

Isolation is structural, enforced at the constructor: the guest app is
built with `(cfg, brain, tasks)` and nothing else. main.py never hands it
the dispatcher, plugin context, memory, notify, or approvals, so a guest
message cannot reach the router, the owner's memory.db, or the iMessage
transport even through a bug. The references do not exist in that
process space.

One deliberate exception: an optional `send_to_owner(text)` closure,
pre-bound by main.py to the owner's chat identifier, taking a single
string. The server builds attribution from its own guest entry, so no
guest can sign another guest's name. Nothing a guest types can choose a
destination, attach a file, or read a result back.

Guest links device-bind on first open; recovery from a wrong-device bind
is token rotation, never a bind bypass.

`tests/test_guestweb.py` guards each of these properties.

## Tradeoffs accepted

- Guest features get rebuilt instead of reused; no shared plumbing with
  the owner app. That cost IS the security property.
- Device binding locks a guest out if anyone else opens their link, and
  the owner checking it counts. Operational rule: never open a guest's
  link; rotate if it happens.
- A second web app to run and test.

## Revisit when

Guests need any owner-side capability. The answer is a new narrow,
pre-bound closure like `send_to_owner`, designed one at a time. Never a
reference to owner internals.
