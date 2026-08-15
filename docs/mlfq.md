# MLFQ agent scheduling in the Ymir kernel

`ymir/kernel/process.py` dispatches agent processes with a **Multi-Level
Feedback Queue**, the scheduler from OSTEP ch. "Scheduling: The Multi-Level
Feedback Queue" (Arpaci-Dusseau). This document maps the textbook rules onto
the implementation and — more importantly — documents every place the real
system forced an adaptation, and why. Read it next to the `MLFQ` sections of
`process.py`; the code comments and this file are written as one artifact.

## The workload (why this isn't a CPU scheduler)

A "job" here is an **agent process**: one `claude -p` subprocess pursuing a
research goal for 1–10 minutes, supervised by an asyncio task. The "CPU" is a
pool of `max_concurrent` (4) execution slots — really a cap on how many Max-plan
subprocesses run at once. Three properties of this workload drive every
adaptation below:

1. **Jobs run once, to completion.** There is no quantum, no context switch,
   no "job returns to the ready queue after its slice." A dispatched agent
   holds its slot until it finishes, fails, times out, or is killed.
2. **Jobs cannot be checkpointed.** `claude -p` has no suspend/resume; killing
   a running agent throws away all its work *and* the Max-quota already spent
   producing it. True preemption is therefore economically wrong, not just
   hard.
3. **Job behavior is invisible until it ends.** A CPU scheduler watches jobs
   yield for I/O and learns their nature; we get one opaque burst per job.

Before this change the kernel had no queue at all: spawn number 5 was refused
with "at capacity". MLFQ replaces refusal with prioritized waiting.

## The textbook rules, and what each became

OSTEP's five rules, quoted loosely, then the mapping.

### Rule 1 — "If Priority(A) > Priority(B), A runs (B doesn't)."

**Kept, as dispatch order.** Three ready queues: Q0 (interactive) > Q1 (batch)
> Q2 (background), `Kernel._ready`. When a slot frees, `_pop_next()` takes the
head of the highest non-empty queue. What we *cannot* do is the implicit other
half of the textbook rule — kick a low-priority *runner* off the CPU when a
high-priority job arrives (see property 2 above). A Q0 arrival waits for the
next free slot; it never evicts a Q2 runner. Priority governs **who waits**,
never **who gets stopped**.

### Rule 2 — "If Priority(A) = Priority(B), A and B run in round-robin."

**Kept, degenerated to FIFO.** Round-robin is FIFO plus time-slicing; with
run-to-completion jobs there are no slices, so equal-priority jobs simply run
in arrival order (`deque.append` / `popleft`). This is the honest limit of
round-robin as the quantum → job length.

### Rule 3 — "When a job enters the system, it is placed at the highest priority."

**Adapted: classification at entry, declared by the caller.** The textbook
starts everyone at Q0 and lets observed behavior sort them downward — it can
afford to, because a CPU-bound job reveals itself within a few quanta. We
observe nothing until a job ends (property 3), so entry class is an **explicit
contract**: `spawn(..., level=)` with

| constant        | level | who                                              |
|-----------------|-------|--------------------------------------------------|
| `Q_INTERACTIVE` | 0     | owner-initiated requests (default — backward compatible; both current call sites, agentctl and the web API, are user-initiated) |
| `Q_BATCH`       | 1     | scheduled / proactive plugin work                |
| `Q_BACKGROUND`  | 2     | best-effort jobs                                 |

The kernel deliberately never guesses a class from the goal text — a string
heuristic would be an invisible, gameable policy. The default `level=0` keeps
every existing caller's behavior identical.

Rule 3's other half — *new* jobs join the queue rather than being refused — is
the headline behavior change: with all slots busy, `spawn()` now **enqueues**
(state `"queued"`, a real state in `STATES`) instead of failing. Unbounded
queues are their own pathology, so admission control caps total queued work at
`max_queued` (12); past the cap, spawn refuses through the *exact* pre-MLFQ
error path (`state="failed"`, detail `"at capacity (…)"`), so callers like
agentctl's "Couldn't spawn — …" message still work unchanged, now as
backpressure instead of the common case.

### Rule 4 — "Once a job uses up its time allotment at a given level, its priority is reduced."

**Adapted the most: demotion is accounting, not preemption.** Each level has a
wall-clock allotment, expressed as a *total-runtime-since-dispatch* threshold:

| level | allotment (stock)          |
|-------|----------------------------|
| Q0    | 120 s (20% of the ceiling) |
| Q1    | 300 s (50%)                |
| Q2    | 600 s = `max_runtime_s`, the pre-existing hard kill |

A runner past its level's threshold is demoted (`level += 1`, logged on the
proc and in the kernel log). **Honestly stated: demotion changes future
dispatch/accounting and observability — the level shown in `ps`, the recorded
history of who overstayed — and nothing about the agent mid-flight.** The
demoted agent keeps its slot and keeps running until the unchanged 600 s
`asyncio.wait_for` ceiling kills it. We considered real mid-flight demotion
(cancel + requeue at a lower level) and rejected it: with no checkpointing,
requeueing restarts the goal from zero, doubling quota spend to deliver the
work *later* — strictly worse on both axes the scheduler cares about. The
bottom allotment being *equal* to the hard ceiling is deliberate: MLFQ must
reorder waiting, never extend any agent's total budget.

Two smaller adaptations:

- **Demotion fires only under contention** (some proc is queued). The task
  brief framed demotion as "exhausts its allotment *while others are queued*",
  and it is the right call here: with empty queues, priority decides nothing,
  so demoting a lone long-runner would be pure log noise.
- **No Rule-4b analog.** The refined textbook rule ("give up the CPU before
  your allotment and you stay at your level" — and its gaming-prevention fix
  of summing usage across slices) has no meaning for jobs that never yield.
  There is nothing to game: one job, one burst, one exit.

### Rule 5 — "After some time period S, move all the jobs in the system to the topmost queue."

**Kept for queued work; adapted in four ways.** Every `boost_interval_s`
(300 s), `_maybe_boost()` moves everything in Q1/Q2 to the tail of Q0
(preserving FIFO order Q0-then-Q1-then-Q2), so background work can starve for
at most one boost period behind a stream of interactive spawns. Adaptations:

1. **Running jobs are not boosted.** OSTEP's "all the jobs in the system"
   includes runners — there, boost restores CPU share to demoted long-runners.
   Here a runner already holds a slot (priority is moot for it), and resetting
   its level would only erase the demotion record; it must *not* reset its
   clock, since boost must never extend the hard ceiling. So Rule 5 applies to
   the ready queues only.
2. **Time is evaluated lazily against an injected clock.** There is no
   dedicated timer; every scheduler entry (`spawn`, each agent exit, each
   tick) checks `clock() - last_boost >= interval`. This is functionally
   equivalent for dispatch, because dispatch decisions *only happen at those
   events* — a boost firing between events could not have changed who runs.
   A coarse ticker (15 s, running only while work is queued, exiting when the
   queues drain) keeps the *accounting* fresh so `ps` doesn't show stale
   levels between events. Correctness never depends on the ticker.
3. **A due boost fires before a new spawn enqueues.** Rule 5 boosts jobs
   already in the system; without this ordering, a background job spawned just
   past the interval would ride the boost straight into Q0 at arrival,
   silently defeating Rule 3's classification.
4. **The boost timestamp resets even when there is nothing to move**, so idle
   hours can't bank an "overdue" boost with the same arrival-time loophole.

## When the scheduler runs

`_schedule()` is synchronous and runs on the event loop, so a pass is atomic —
no locks. Its order is fixed: demotions (Rule 4), then boost (Rule 5), then
fill free slots from the highest non-empty queue (Rules 1–3). It is pumped by
every scheduling event:

- **spawn** — enqueue, then pump (an uncontended spawn dispatches itself
  synchronously, so `spawn()` still returns a `"spawned"` proc with `_task`
  set, exactly as before MLFQ).
- **agent exit** — `_run()` wraps the supervisor body in `try/finally`; the
  finally pumps on *every* exit path (done, failed, timeout, kill/cancel
  unwinding), which is precisely the set of slot-freeing events.
- **the ticker** — timeliness only, as above.
- **kill of a queued proc** — no task exists yet, so `kill()` removes it from
  its ready queue (searching all levels — a boost may have moved it) and marks
  it killed directly; `_run` never owns it. Kill of a *running* proc is
  unchanged (flag + cancel; `_run` owns terminal state) and its freed slot is
  handed on by the finally-pump.
- **shutdown** — sets `_shutting_down` *first* (so the dying runners'
  finally-pumps can't dispatch fresh work mid-teardown), sweeps queued procs
  to `killed("kernel shutdown")`, cancels the ticker and all runners, awaits
  them.

## Observability

- `AgentProcess.as_dict()` gains `level`, `queued` (entered a ready queue) and
  `dispatched` (won a slot) timestamps; `dispatched - queued` is the
  scheduling latency.
- `AgentProcess.running` still means "holds a slot" (spawned/running) — the
  concurrency check counts it. The new `alive` (queued too) is what retention
  (`ProcessTable._trim`) and shutdown sweep on, so a queued proc can never be
  trimmed or miscounted as occupying a slot.
- agentctl's `ps` shows the level per row (`a1b2c3d4 · running · Q1 · 87s · …`)
  and a queued count in the header; spawning into a busy kernel now replies
  "queued — it'll start as soon as a slot frees" instead of "couldn't spawn".

## Knobs (Kernel constructor)

| parameter          | default                          | meaning                             |
|--------------------|----------------------------------|-------------------------------------|
| `max_concurrent`   | 4                                | execution slots                     |
| `max_queued`       | 12                               | total ready-queue cap (backpressure)|
| `level_allotments` | (120, 300, 600) via `max_runtime_s` × (0.2, 0.5, 1.0) | cumulative demotion thresholds; last = hard kill |
| `boost_interval_s` | 300                              | Rule 5 period                       |
| `clock`            | `time.time`                      | injectable — tests drive time       |

## Testing (tests/test_mlfq.py)

No real sleeps and no live brain calls, per the repo's offline-verification
rule: the kernel's one execution coroutine (`_attempt`) is monkeypatched with
a stub gated on per-proc `asyncio.Event`s (tests decide exactly when each
"agent" finishes), and time is a `FakeClock` advanced explicitly through the
`clock` parameter. Covered: enqueue-when-full, cross-level dispatch order,
FIFO within a level, the queued-work cap, the concurrency cap end-to-end,
demotion accounting (and its absence without contention), boost, the
no-starvation property, the new-spawn/boost ordering, and kill of queued and
running procs. 14 tests, ~10 ms.

## Honest limitations

- **No preemption, ever** — a 600 s Q2 runner delays a Q0 arrival by up to its
  remaining runtime. The fix would be checkpointable agents, not scheduler
  cleverness.
- **Demotion timing is event-granular** (scheduling events + the 15 s ticker),
  so a level shown in `ps` can lag by up to one tick. Dispatch decisions are
  unaffected.
- **Entry classification is trust-based**: a caller can claim `Q_INTERACTIVE`
  for batch work. All callers are in-repo code, so this is a convention, not a
  security boundary (the security boundary — the agent tool lock — is
  unchanged and orthogonal).
- **FIFO within a level is not round-robin fairness**: one long Q0 job delays
  later Q0 jobs; with no slicing there is no cure inside one level.
