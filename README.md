# Ymir

[![tests](https://github.com/alikhxn5/ymir-public/actions/workflows/tests.yml/badge.svg)](https://github.com/alikhxn5/ymir-public/actions/workflows/tests.yml)

Ymir is an always-on personal assistant that runs as a background daemon on one
Mac. You text it in your own iMessage self-chat and it answers there, or you
open the same assistant as a private web app over your Tailscale network.

Underneath the chat window is a Python 3.14 asyncio process supervised by
launchd: 67 auto-discovered plugins covering 136 routable intents, SQLite
conversation memory, a scheduler that plugins register proactive jobs against,
and a small agent kernel that runs longer research tasks with priority queues
and resumable checkpoints. Two constraints shaped almost every design decision
in it. It never calls the Anthropic API; every model call shells out to the
`claude` CLI on a Claude Max subscription, and the repo budgets roughly 60 to 90
seconds of wall time per call ([`ymir/kernel/orchestrator.py:22`](ymir/kernel/orchestrator.py)),
so routing, skill selection and memory recall are all deterministic Python and
the common path spends exactly one model call. And it is treated as software
that can hurt its owner if it misbehaves, so agent tool access is deny-by-default
behind a central capability manifest, guests get a physically separate app
process, privileged actions require a texted YES, and three watchdog layers watch
each other.

## Counted scale

`tests/test_readme_numbers.py` parses this table and checks every figure in it
against a live count. If the code and this document drift apart, the suite goes
red. That test exists because the first draft of this section asserted nine
numbers from memory and two were already wrong the same afternoon.

| | | checked |
|---|---|---|
| plugins | 67 | against live discovery, exactly |
| routable intents | 136 | against live discovery, exactly |
| test files | at least 120 | as a floor, against `tests/*.py` |
| test methods | at least 3,300 | as a floor, against the count the runner reports |
| the `ymir/` package | about 58,000 lines | within 5% |
| the agent kernel | about 3,700 lines | within 5% |

Counts that change with every commit, like tracked files and commit totals, are
deliberately not here. A number nobody can keep true is worse than no number.

The badge above is the same suite run on a GitHub macOS runner, which is the
only part of this document that is evidence rather than assertion. Everything
in the suite is offline by construction: no model calls, no network, no
Messages database, no launchd.

Check the first two yourself in one command:

```sh
python -c "from ymir.plugins.base import discover; ps=discover(); \
print(len(ps), 'plugins,', len({i for p in ps for i in p.intents}), 'intents')"
```

## The request path

```
 iMessage self-chat ──┐
                      ├──▶ Dispatcher ──▶ gate: regex + aliases, 0 model calls
 owner web (tailnet) ─┘    router.py          │ miss
                               │              ▼
                               │        route: 1 haiku call against the
                               │              live plugin catalog
                               │              │
                               │              ▼
                               │   ┌──────────────────────────────┐
                               │   │ one plugin handler           │
                               │   │   or                         │
                               │   │ the agent kernel:            │
                               │   │ plan > fan out > synthesize  │
                               │   │      > verify > gap fill     │
                               │   └──────────────┬───────────────┘
                               │                  │ every model call
                               │                  ▼
                               │   ╔══════════════════════════════╗
                               │   ║ capabilities.plan_call       ║
                               │   ║ principal AND requested tool ║
                               │   ║ --permission-mode manual     ║
                               │   ║ --disallowedTools <tier>     ║
                               │   ╚══════════════┬═══════════════╝
                               │                  ▼
                               │           claude -p subprocess
                               ▼
                    reply_guard ▸ send ▸ memory ▸ hash-chained audit

 guest web ──▶ a SEPARATE FastAPI app on its own port. It holds no reference to
               the Dispatcher, memory, notify or approvals. It reaches a
               tool-free chat entry point and one pre-bound send-to-owner
               closure, and nothing else.
```

The double-walled box is the point of the picture. No agent, plugin or guest
path reaches a model without passing through it.

## What it looks like

<img src="docs/img/owner-web-app.png" alt="The Ymir owner web app on a phone, mid-conversation" width="360">

The owner web app over the tailnet. The strip under the title is the live
status poll: `LIVE`, the advertised plugin count, uptime, version. It reads
`SEVERED` when the daemon is unreachable, which is the first thing you see when
something has gone wrong.

The conversation in this image is synthetic. It was produced by serving the
real UI against a throwaway state root, because the genuine article is full of
the owner's mail, calendar and messages. The interface, the plugin count and
the version are real; only the six messages are staged.

Still worth capturing and deliberately not faked:

- **An approval gate firing.** The prompt the daemon emits before a privileged
  action, with the approve and deny control. That is what turns the approval
  section below from a claim into evidence.
- **The morning brief landing in iMessage**, which is what shows the daemon
  runs unattended on a schedule rather than only when spoken to.

## The hard parts

### An allowlist is not a lock in headless `claude -p`

In headless mode `--allowedTools` is only an auto-approve list. Tools missing
from it fall through to the CLI's own permission classifier, which will
auto-run commands it considers safe. An adversarial review of this repo
empirically reproduced an agent running Bash while holding a read-only tool
list, so the obvious defence of passing a short tools list did nothing
([`tests/test_tool_lock.py:1-14`](tests/test_tool_lock.py) records that history
at the top of the file that guards it).

The lock is structural instead. Every tool loop runs `--permission-mode manual`,
which denies by default and cannot prompt in headless mode, plus an explicit
`--disallowedTools` list, which always wins
([`ymir/brain.py:503-505`](ymir/brain.py)). Six deny tiers exist for six threat
shapes, each written out with its reasoning at
[`ymir/brain.py:166-229`](ymir/brain.py): `_EXEC_DENY` for shell and write tools,
`_AGENT_DENY` which adds WebFetch so an autonomous agent cannot make an
agent-chosen outbound request, `_JUDGE_DENY` which grants no tools at all
because judged text embeds untrusted web content, `_BRIEF_DENY`,
`_TRUSTED_GUEST_DENY`, and `_REWRITE_DENY` for text that gets mailed back to the
third party who supplied it. `tests/test_tool_lock.py` pins the wiring, including
an AST scan over every plugin source at line 422 that exists because one plugin
had already slipped a bad tool pair past review.

See [ADR 004](docs/decisions/004-agent-tool-lock.md).

### A capability manifest, and attribution that survives asyncio

The invariant is that private data, untrusted content and an outbound channel
must never meet in one loop. That used to live in a comment plus whatever each
plugin remembered to pass in `tools=[]`, and it failed in practice.

It is now a table. [`ymir/capabilities.py:190`](ymir/capabilities.py) maps 71
named principals to capability sets. 45 of them hold only `reply-channel` and no
tools at all, 7 hold `network`, 8 hold `private-data`, exactly one holds `mail`
and one holds `mail-write`, and the `guest` principal holds nothing. `plan_call`
([`ymir/capabilities.py:954`](ymir/capabilities.py)) intersects the tools a
caller asked for with that principal's row, emits bare-tool deny rules for
capabilities it lacks, rewrites reads into path-scoped allow rules over
configured roots, and gates the `--add-dir` workspace on the read capability so
a guest-facing call carries no workspace at all
([`ymir/capabilities.py:1012`](ymir/capabilities.py)). A plugin may declare its
own capabilities, and that declaration is intersected with the manifest, so it
can only narrow a grant.

Attribution was the harder half. A stack walk cannot identify the calling plugin
once `asyncio.create_task` or `wait_for` has detached the frame chain. So
`Plugin.__init_subclass__` wraps every coroutine a plugin class defines in a
ContextVar principal scope ([`ymir/plugins/base.py:73-125`](ymir/plugins/base.py)).
A Task copies that context at creation, which means a scheduler job registered as
a bound method still carries the right principal when it fires hours after
`handle()` returned.

### Running a daemon on a subscription CLI

Auth comes from a keychain OAuth login rather than an API key, each call is a
subprocess that takes tens of seconds, and quota is shared with the owner's own
interactive usage. `config.load()` hard-locks `models.backend` to `claude-code`
regardless of what `config.json` says
([`ymir/config.py:250`](ymir/config.py)), and both `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` are stripped from every subprocess environment
([`ymir/brain.py:386-387`](ymir/brain.py)), so a stale key in the shell cannot
quietly move the daemon onto paid API billing.

The latency budget then shapes everything downstream:

- A deterministic gate answers some messages with no model call at all: prefixes
  like `mac:` and `remember `, exact short command aliases, and bare SoundCloud
  or YouTube links ([`ymir/brain.py:1013`](ymir/brain.py)).
- Skill selection adds zero calls. The owner writes markdown playbooks under
  `skills/`, and selection scores the intent the one existing routing call
  already returned plus literal keyword matches, in pure Python, then folds the
  chosen bodies into the `system=` of a call the plugin was going to make anyway
  ([`ymir/skills.py:22-29`](ymir/skills.py), [`ymir/router.py:13-20`](ymir/router.py)).
- `kernel.planner.triage` is free and decides whether the planning call is worth
  making at all; a narrow bounded lookup skips it
  ([`ymir/kernel/planner.py:272`](ymir/kernel/planner.py)).
- The architect stage replaces the orchestrator's final synthesis call instead of
  adding one ([`ymir/kernel/architect.py:8-13`](ymir/kernel/architect.py)).
- The reply quality judge is sampled, daily-capped, and runs after the reply is
  already sent, so it can never add latency or gate delivery
  ([`ymir/router.py:358-368`](ymir/router.py)).

See [ADR 003](docs/decisions/003-max-plan-backend.md) and
[ADR 002](docs/decisions/002-two-model-routing.md).

### MLFQ without preemption, durability without snapshots

The kernel is 3,749 lines under `ymir/kernel/`. It runs long agent processes with
a lifecycle and a process table, three FIFO ready queues (interactive, batch,
background), and a planner that decides whether a goal is worth fanning out
across parallel subagents at all. Fan-out is refused for coherent, write-heavy
work and reserved for read-heavy breadth, with the reasoning stated at
[`ymir/kernel/orchestrator.py:1-38`](ymir/kernel/orchestrator.py).

The textbook multi-level feedback queue assumes you can preempt a running job
when it exhausts its allotment. A `claude -p` subprocess cannot be frozen and
thawed, and killing one mid-flight destroys both its work and the quota already
spent on it. So demotion here changes accounting only. A runner that outlives its
level's wall-clock allotment while other work is waiting drops a level, which
affects what it receives next, and a periodic boost promotes queued work back to
the top queue so nothing starves
([`ymir/kernel/process.py:1065`](ymir/kernel/process.py),
[`ymir/kernel/process.py:1092`](ymir/kernel/process.py)).

The same constraint kills the obvious durability story, because there is no
process image to snapshot. Durability moved up to the application layer: the
agent emits a structured `Checkpoint` inside the reply it is already writing, the
kernel persists it, and a killed or restart-interrupted process is resumed by a
fresh call handed that record
([`ymir/kernel/process.py:321`](ymir/kernel/process.py),
[`ymir/kernel/process.py:1502`](ymir/kernel/process.py)). Resume re-enters
through the same read-and-research-only `SAFE_TOOLS` lock
([`ymir/kernel/process.py:105`](ymir/kernel/process.py)) and is bounded by a
max-resume count so it cannot loop on the owner's quota. The full mapping of the
textbook rules onto this implementation is in [`docs/mlfq.md`](docs/mlfq.md).

### Guest isolation by construction

Invited guests reach a second loopback FastAPI app on its own port. The isolation
is enforced at the constructor rather than by role checks: `main.py` hands the
guest transport `(cfg, brain, tasks)` plus a small number of narrow keyword
hooks, and never the dispatcher, the plugin context, memory, notify or approvals
([`ymir/main.py:198-282`](ymir/main.py),
[`ymir/transports/guestweb.py:743`](ymir/transports/guestweb.py)). Those
references do not exist in that app's reference graph, so a guest message cannot
reach the router or the owner's `memory.db` even through a bug.

The one outbound capability is a pre-bound closure that takes a single string and
has its destination fixed by `main.py`. It was chosen over the owner's `notify`
helper deliberately, because `notify(chat_id, Reply)` can send anywhere and can
carry files. Attribution is built server-side from the roster entry, so one guest
cannot sign another guest's name. Replies come from a tool-free chat entry point
([`ymir/brain.py:792`](ymir/brain.py)) with the empty-capability `guest`
principal bound. Guest links device-bind on the first device that opens them, and
recovery from a wrong-device bind is token rotation.

The tradeoff is written down: guest features get rebuilt instead of reused, and
that cost is the security property. See
[ADR 007](docs/decisions/007-guest-isolation.md).

### Watchdogs that do not lie

launchd `KeepAlive` only restarts a process that exits, so a hung poll loop stays
down forever while launchd reports the job healthy. The canonical failure here is
real: a `brew upgrade python` moves the interpreter, the path-pinned Full Disk
Access grant stops applying, and iMessage reads wedge silently.

Three layers cover each other. `scripts/watchdog.sh` runs every 300 seconds
(`scripts/com.adept.ymir.watchdog.plist.template:20-21`) and probes five signals:
heartbeat freshness against a 180 second staleness bound, the web port, whether
the launchd job is actually loaded, a Full Disk Access canary, and whether the
in-daemon monitor registered its self-check after the last boot
(`scripts/watchdog.sh:63`, `:212-223`, `:241-306`). It self-heals through
`launchctl kickstart` before paging, except for the two canaries that a restart
cannot fix. The in-daemon `selfmonitor` plugin probes the watchdog's own liveness
stamp and its launchd job in the other direction
([`ymir/plugins/selfmonitor.py:432`](ymir/plugins/selfmonitor.py)), which is the
mutual dead-man switch. A third watcher runs on a second Mac and is the only
check that is not on the box it watches, which is the only way an outage that
takes the whole host still reaches somebody. That script is not in this
repository: it probes one specific domain and two specific machines, so it is
configuration of a deployment rather than part of the system.

Alerting is its own problem and has its own postmortem in the code. The old
shell alerters logged sends they had not made: every call threw away
`osascript`'s exit status and wrote its debounce stamp regardless of outcome, so
a page that reached nobody still bought hours of silence
([`scripts/lib/notify.sh:1-30`](scripts/lib/notify.sh) carries the postmortem at
the top of the file that fixes it). A log audit on 2026-08-04 put the delivery
rate at zero over the preceding weeks. That count came from runtime logs, which
are not in this repository, so take the mechanism from the code and the number
on trust or not at all. The
replacement is one sender that prints exactly one of `delivered`, `failed` or
`hung`, returns non-zero for anything that is not a confirmed delivery, and
bounds the whole call with a hard timeout because Messages' service enumeration
can hang forever. Debounce stamps are written only on a confirmed delivery and
read only when they record one
([`scripts/lib/notify.sh:161`](scripts/lib/notify.sh),
`scripts/watchdog.sh:378`), so an undelivered page buys no silence.

What is still uncovered is written down instead of papered over.
[`ASSUMPTIONS.md`](ASSUMPTIONS.md) lists what the design leans on and marks the
rows that are untested. See [ADR 006](docs/decisions/006-watchdog-design.md).

### iMessage is not a message queue

`chat.db` is an undocumented schema read through a path-pinned TCC grant, and
Messages-in-iCloud re-syncs re-insert old messages as brand new rows at higher
ROWIDs. That happened on 2026-07-22: a full day of messages came back and got
answered a second time, which means a rowid cursor is not a message identity.

Each re-inserted copy keeps the original message's guid, so the replay guard is a
bounded ring of 2,000 seen guids, sized against the real math that every consumed
row burns a slot including the daemon's own replies and proactive notifications
([`ymir/transports/imessage.py:36-49`](ymir/transports/imessage.py)). Loop
prevention, for the case where the daemon writes into the same chat it reads, is
a reply marker glyph. Polling and `osascript` sending both run in the thread pool
so neither SQLite nor AppleScript blocks the event loop. See
[ADR 005](docs/decisions/005-imessage-surface.md).

### Approvals and a tamper-evident log

A plugin awaits `ctx.approvals.ask` and the owner's next YES or NO in that chat
resolves it ([`ymir/approval.py:210`](ymir/approval.py)). The NO vocabulary is
deliberately wider than YES, because a wrong YES runs something nobody approved
and a wrong NO only cancels. Silence is a NO. An unrecognised reply gets a free
reprompt rather than burning a routing call
([`ymir/router.py:136-151`](ymir/router.py) consumes pending approval answers
before anything else in the dispatcher runs). The device plugin's action tier
reads no configuration flag at all: `classify()` is fail-closed, anything that
is not clearly a read-only question is an action, and a missing approval
channel, an exception or a timeout all resolve to NO ([`ymir/plugins/device.py:140-148`](ymir/plugins/device.py),
[`ymir/plugins/device.py:253-278`](ymir/plugins/device.py)). A structural
denylist refuses some targets outright, where no approval can override
([`ymir/plugins/device.py:237-246`](ymir/plugins/device.py)). Approval gates are
also used by the shopify, inbox, icloud, devjob, webdev and selfupdate plugins.

Approvals, outbound messages, agent spawns and config changes land in an
append-only SQLite log where every row stores `sha256(prev_hash + canonical row
content)` from a fixed genesis, and `verify_chain()` returns the index of the
first broken row ([`ymir/audit.py:128`](ymir/audit.py),
[`ymir/audit.py:239`](ymir/audit.py)). Message bodies are never logged; callers
record length and a hash instead. The known limitation is stated in the module
docstring: a pure hash chain cannot self-detect truncation of its newest rows.

Separately, `ymir/integrity.py` records a sha256 manifest of every Python file,
the launchd plists, `requirements.txt`, `run.sh` and the scripts, plus a hash-only
entry for `config.json`, and `verify()` reports additions, removals and
modifications by severity alongside git drift and a `memory.db` integrity check
([`ymir/integrity.py:246`](ymir/integrity.py),
[`ymir/integrity.py:315`](ymir/integrity.py)).

### Outbound reply guard

Every reply passes one seam before it is sent. Eight deterministic regex
validators check for credential shapes (Anthropic keys, generic `sk-` keys, AWS
keys, GitHub tokens, Slack tokens, private key blocks, JWTs, and a loose
password pair). Only the seven high-confidence rules may block in enforce mode;
the password-pair rule is informational forever, because "your wifi password: X"
may be exactly what the owner asked for and a guard that eats real answers is
worse than no guard ([`ymir/reply_guard.py:55-68`](ymir/reply_guard.py)).
Findings carry the match length and never the match itself, so writing a finding
to a log cannot re-leak the secret it found.

## Tests

```sh
bash scripts/test.sh          # 128 files, 3,540 test methods
bash scripts/test.sh -q
bash scripts/healthcheck.sh   # end-to-end against the running daemon
```

Never run a bare `python -m unittest discover -s tests` here, and the suite will
tell you so. `discover -s tests` puts `tests/` on `sys.path` and imports the
modules as top-level names, which means `tests/__init__.py` never executes and no
import-order trick can redirect anything. Before this was fixed the suite wrote
the production checkout: `data/provider_health.json`, `data/route_shadow.jsonl`,
`work/`, and rows appended to the hash-chained `data/audit.sqlite3`. Since
`scripts/selfupdate.sh` runs the suite inside the production tree, the blast
radius was live state at the exact moment the service was being replaced.

The state root now comes from a `YMIR_DATA_DIR` environment variable that
`scripts/test.sh` points at a fresh `mktemp` sandbox, and
[`tests/test_isolation.py`](tests/test_isolation.py) fails loudly if the suite is
ever started without it, so an unsafe run is a red test rather than silent
corruption. The override deliberately moves the data and work roots only.
`ROOT` still points at the checkout, because `ROOT` anchors source confinement in
`capabilities.read_confinement` and redirecting it would quietly change what the
security tests assert (`tests/test_isolation.py:44-50`).

CI runs this suite on a GitHub macOS runner on every push to `main` and every
pull request, and the badge at the top of this file reports the result. That is
what proves the offline suite passes on a machine that is not this one. It
proves nothing about the daemon: the runner has no launchd job, no Messages
database and no working `claude` CLI, so whether Ymir serves anybody else's Mac
is still untested.

## What broke

Four incidents in this repo produced structural fixes rather than patches, and
each one is documented at the code that fixes it:

1. **Alerts logged as sent, delivered to nobody.** Every shell alerter
   discarded `osascript`'s exit status, logged success and stamped its debounce
   file. Fixed by one sender that reports delivered, failed or hung, and by
   stamping only on confirmed delivery
   ([`scripts/lib/notify.sh:1-30`](scripts/lib/notify.sh)).
2. **A day of messages answered twice.** An iCloud re-sync re-inserted old
   messages at new ROWIDs on 2026-07-22. Fixed with a guid ring, because guid
   survives the re-insert and rowid does not
   ([`ymir/transports/imessage.py:36-49`](ymir/transports/imessage.py)).
3. **The test suite wrote production state**, including rows into the
   hash-chained audit log, and `selfupdate.sh` ran it inside the live tree. Fixed
   with `YMIR_DATA_DIR` and a test that fails when it is missing.
4. **An agent ran Bash while holding a read-only tool list.** Fixed by moving from
   an allowlist to `--permission-mode manual` plus an explicit deny list, with
   `tests/test_tool_lock.py` and an AST scan over plugin sources so it cannot
   regress silently.

One operational note that belongs with them: after any deploy, the integrity
baseline has to be re-recorded through `ymir.integrity.baseline(reason=...)`, or
the tamper check alarms on the deploy itself (`CLAUDE.md:105-107`).

## What this is not

- **One user, one machine.** Ymir serves from exactly one Mac at a time, so the
  Full Disk Access grant, the tailnet address and the launchd agents all live in
  one place. A second Mac observes it from outside and can take over, and the
  two never serve at once
  ([ADR 008](docs/decisions/008-single-host-tunnel.md)).
- **macOS only, and it needs a Claude Max subscription.** The backend is locked
  to the `claude` CLI in code. There is no API-key path, by design.
- **No HA, no multi-tenancy.**
- **The web server is not simply local-only.** It accepts connections from the
  CIDR allowlist in `config.json` (loopback plus the tailnet range) *or* from a
  verified Cloudflare Access identity when the four `web.access_*` fields are
  configured, and a JWT that fails verification is rejected
  ([`ymir/transports/web.py:405-425`](ymir/transports/web.py)). The bearer token
  guards `/api` and `/ws` (compared with `hmac.compare_digest`); the static UI
  shell is served to an allowlisted IP without one.
- **`limits.daily_token_cap` is accounting, not a spend stop.** Token usage is
  recorded per day and per model, but the cap check is guarded by
  `if not self.ctx.brain.cc` (`ymir/router.py:167-170`) and the backend is
  hard-locked to `claude-code`, so on this deployment the cap never fires.
- **Two auxiliary files still hardcode absolute paths.** No Python module and
  none of the three service scripts do: `ymir/config.py:15` derives `ROOT` from
  the package location, and `run.sh`, `scripts/watchdog.sh` and
  `scripts/healthcheck.sh` derive the repo root from their own location, and
  `tests/test_publishable.py` fails the build on any absolute `/Users/<name>`
  path that is not one of the documented placeholders. A launchd plist cannot
  do that, so the repo tracks `scripts/*.plist.template` with a `__YMIR_DIR__`
  placeholder and `scripts/render-plists.sh` writes the real files, which are
  gitignored.
- **MIT licensed**, but this is a personal system rather than a product. It
  wants a Claude Max subscription, macOS, one machine, Full Disk Access and a
  tailnet. Read it for the engineering; it is not trying to be installable by
  strangers.

## Install

```sh
cd ~/ymir
./install.sh
```

`install.sh` is idempotent. It creates `.venv`, installs `requirements.txt`,
renders the launchd plists for this checkout, and generates `config.json` from
`config.example.json` with a fresh 32 hex character web token, leaving an
existing `config.json` untouched (`install.sh:16-52`). Then, by hand:

1. Run `claude` once and sign in to the Claude Code account whose Max plan Ymir
   should use. Ymir is hard-locked to the CLI and needs no Anthropic API key in
   `config.json`. Set `imessage.chat_identifier` to your self-chat identifier.
2. Grant **Full Disk Access** to `<repo>/.venv/bin/python` (System Settings,
   Privacy & Security, Full Disk Access) so Ymir can read Messages' `chat.db`.
   Re-grant after any `brew upgrade python`, because the grant is pinned to the
   interpreter path.
3. Load the launchd agents:

```sh
cp scripts/com.adept.ymir.plist scripts/com.adept.ymir.watchdog.plist scripts/com.adept.ymir.healthcheck.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.watchdog.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.healthcheck.plist
```

The daemon runs `run.sh` under `caffeinate` with `KeepAlive` set
(`scripts/com.adept.ymir.plist.template:11-21`, `run.sh:28`). It touches
`.heartbeat` every 15 seconds (`ymir/main.py:30-33`), which is what the watchdog
probes. `data/ymir.log` rotates itself at 5 MB with three backups
(`ymir/log.py:134-135`); the watchdog rotates `data/launchd.log`,
`data/watchdog.log` and `data/healthcheck.log` (`scripts/watchdog.sh:137-146`).

### Where the paths come from

A launchd plist needs literal absolute paths and cannot derive anything. So the
repo tracks `scripts/*.plist.template` with a `__YMIR_DIR__` placeholder, and
`scripts/render-plists.sh` writes the real `scripts/*.plist` next to them
(`scripts/render-plists.sh:70`). `install.sh` runs it; the rendered files are
gitignored (`.gitignore:15-16`). If you move the checkout, unload the old jobs,
re-render, re-copy and bootstrap again:

```sh
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.healthcheck.plist 2>/dev/null || true
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.watchdog.plist 2>/dev/null || true
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.plist 2>/dev/null || true
bash scripts/render-plists.sh
cp scripts/com.adept.ymir.plist scripts/com.adept.ymir.watchdog.plist scripts/com.adept.ymir.healthcheck.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.watchdog.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.adept.ymir.healthcheck.plist
```

### Phone setup

1. Install **Tailscale** on the iPhone and sign in to the same tailnet as this
   Mac.
2. Get the Mac's tailnet address with `tailscale ip -4` (a `100.x.y.z` address)
   and put it in `web.host` in `config.json`. The example default is loopback
   and cannot accept phone connections.
3. Restart Ymir and open `http://TAILNET-IP:8787` in Safari. The port is
   `web.port`.
4. Paste the `web.token` value from `config.json` when prompted.
5. Share, then **Add to Home Screen**.

## Where to start reading

If you open one file, open [`ymir/capabilities.py`](ymir/capabilities.py). It is
the table every model call in the system is checked against, and the module
docstring argues for the direction of enforcement.

After that:

- [`ymir/router.py`](ymir/router.py), the one path every message takes.
- [`ymir/brain.py:166-229`](ymir/brain.py), the six tool deny tiers and why each
  one exists.
- [`ymir/kernel/orchestrator.py`](ymir/kernel/orchestrator.py) and
  [`ymir/kernel/process.py`](ymir/kernel/process.py), the agent kernel.
- [`docs/decisions/`](docs/decisions/), eight ADRs covering the modular monolith,
  two-model routing, the Max-plan backend, the agent tool lock, the iMessage
  surface, the watchdog design, guest isolation, and the single-host tunnel.
- [`ASSUMPTIONS.md`](ASSUMPTIONS.md) for what this design leans on and which of
  those assumptions are still untested.
- [`ROADMAP.md`](ROADMAP.md) for what is next.
