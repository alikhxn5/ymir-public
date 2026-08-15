"""Fibonacci backoff — the one escalation curve for every retry loop.

Ymir's failure loops all used to retry on a FIXED interval: the iMessage
transport hammered a locked/FDA-revoked chat.db every poll_seconds forever,
and a scheduler job dying with the same error re-ran (and re-logged, and
re-fed the selfmonitor's error ledger) at its full cadence. Fibonacci grows
gently (1, 1, 2, 3, 5, 8, ...) — much friendlier than doubling for loops
that usually recover after one or two beats — and a hard cap keeps the
worst-case recovery latency bounded.

Two shapes, both tiny and dependency-free:

  * ``fib_delay(n, base, cap)`` — pure function: the delay for the n-th
    consecutive failure. ``fib_delay(0) == 0`` so a first failure can retry
    at the normal cadence and only REPEAT failures space out (the
    scheduler's contract).
  * ``Backoff`` — a stateful counter for loops: ``next()`` returns the
    current delay and escalates, ``reset()`` snaps back to the start on
    success. Optional jitter (fraction of the delay, uniform) prevents
    lockstep thundering when several loops share a resource; it defaults
    OFF so behaviour stays deterministic and testable.

Healthy-path timing is never this module's business: callers sleep their
normal interval on success and only consult the backoff on failure.
"""

from __future__ import annotations

import random

__all__ = ["Backoff", "fib_delay"]

# Enough terms that any sane (base, cap) pair saturates long before the end;
# the cap, not the table, is the real bound.
_MAX_STEPS = 32


def _fib(n: int) -> int:
    """fib(1) == fib(2) == 1, fib(3) == 2, ... n is clamped to [1, _MAX_STEPS]."""
    n = max(1, min(int(n), _MAX_STEPS))
    a, b = 1, 1
    for _ in range(n - 1):
        a, b = b, a + b
    return a


def fib_delay(n: int, base: float, cap: float) -> float:
    """Delay for the n-th consecutive failure: min(base * fib(n), cap).

    ``n <= 0`` returns 0.0 — "no failures yet" and "first failure retries at
    the normal cadence" are both expressed by the caller passing streak-1.
    """
    if n <= 0 or base <= 0:
        return 0.0
    cap = max(0.0, cap)
    return min(base * _fib(n), cap)


class Backoff:
    """Escalating sleep for a retry loop. next() escalates, reset() forgives.

    >>> b = Backoff(base=2.0, cap=10.0)
    >>> [b.next() for _ in range(5)]
    [2.0, 2.0, 4.0, 6.0, 10.0]
    >>> b.reset(); b.next()
    2.0
    """

    def __init__(self, base: float = 1.0, cap: float = 60.0, jitter: float = 0.0):
        if base <= 0:
            raise ValueError("base must be > 0")
        if cap < base:
            raise ValueError("cap must be >= base")
        if not (0.0 <= jitter <= 1.0):
            raise ValueError("jitter must be within [0, 1]")
        self.base = float(base)
        self.cap = float(cap)
        self.jitter = float(jitter)
        self.failures = 0  # consecutive failures recorded so far

    def peek(self) -> float:
        """The delay the NEXT failure would sleep, without recording one."""
        return fib_delay(self.failures + 1, self.base, self.cap)

    def next(self) -> float:
        """Record one failure and return how long to sleep (jitter applied)."""
        self.failures += 1
        delay = fib_delay(self.failures, self.base, self.cap)
        if self.jitter:
            # ± jitter fraction, clamped to [base, cap] so a jittered value
            # can neither undercut the floor nor exceed the promised bound.
            spread = delay * self.jitter
            delay = min(self.cap, max(self.base, delay + random.uniform(-spread, spread)))
        return delay

    def reset(self) -> None:
        """Success: the next failure starts the sequence over."""
        self.failures = 0
