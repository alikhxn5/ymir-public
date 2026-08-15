# Ymir Blue-Team Plan

*Self-defense for a personal assistant that holds the keys to everything.*

Written 2026-07-27 after a three-agent audit of the live tree at `ba4f6e7`
(defensive posture, attack surface, detection stack). Every finding below carries
a `file:line`. Severity is about **blast radius on this machine**, not CVSS.

---

## 1. Threat model — what we are actually defending

Ymir is not a webapp with users. It is one person's daemon that holds, at once:

- **The private data leg** — the entire iMessage archive (`chat.db`), extracted
  personal facts, Canvas coursework, health exports, Shopify/Instagram/Gmail
  credentials, and read access to all of `$HOME`.
- **The untrusted content leg** — it ingests web pages, search results, forum
  sentiment, instructor-authored assignment text, scraped SoundCloud pages, and
  email bodies, and feeds them into LLM prompts.
- **The action leg** — it can send iMessages, write files, drive the mouse and
  keyboard, run shell commands, push git branches, deploy sites, and mutate a
  live Shopify store.

That is the **lethal trifecta** in one process. The realistic adversaries:

| # | Adversary | Entry point | What they get |
|---|---|---|---|
| T1 | **Indirect prompt injection** | A fetched page, a Canvas assignment body, a forum post, an email | Steers an agent that also holds an outbound channel or shell |
| T2 | **Whoever holds the web token** | `?token=` in a URL, browser history, a shoulder-surf | Every `/api/*` route, including desktop control |
| T3 | **Anyone who lands one message** in the watched chat | iMessage to `the watched number` | The router — and through it, the `device` intent |
| T4 | **A malicious upstream API** | Canvas or Shopify `Link: rel=next` header | The Canvas / Shopify credential itself |
| T5 | **Local process or another account** on the Mac | Filesystem | `data/memory.db` — the whole message archive |
| T6 | **Silent failure** (not an attacker) | Anything | Ymir stops defending and nobody finds out |

T6 is not a footnote. On this system the failure mode of the *monitoring* is
total silence, which is also the healthy signal. A defense you cannot observe is
a defense you do not have.

---

## 2. What is already good — do not regress these

The audit's most useful output was confirming the core lock is real:

- **Deny-by-default tool loop.** Every `brain._cc` call runs
  `--permission-mode manual` **plus** an explicit `--disallowedTools` deny list
  (`ymir/brain.py:85-95`, `:186-196`). CLAUDE.md's insight is correct and
  load-bearing: an allowlist alone is *not* a lock, because non-allowlisted tools
  fall through to the CLI's default classifier. Guarded by `tests/test_tool_lock.py`.
- **Kernel agents are read/research-only.** `SAFE_TOOLS = [Read, Glob, Grep,
  WebSearch]`, fixed and not caller-supplied (`ymir/kernel/process.py:79`).
- **Judges get zero tools** (`_JUDGE_DENY`, `brain.py:95`) because they ingest
  untrusted text by definition.
- **No shell injection anywhere.** Repo-wide: no `eval`, no `exec()`, no
  `os.system`, no `pickle`, no `yaml.load`. Every subprocess is argv-form; every
  AppleScript uses `on run argv` / `item N of argv` with no interpolation; all SQL
  is parameterized. The single `shell=True` (`ymir/plugins/devjob.py:350`) takes
  its command from the config allowlist, never from a message.
- **Secrets in Keychain, not config** (`ymir/config.py:111-125`); API key stripped
  from every child env (`brain.py:147-159`); `config.json` is `0600`.
- **Web transport basics** — CIDR allowlist with IPv4-mapped normalization,
  constant-time bearer compare on HTTP, `/api/file` confined to `WORK/`, upload
  name sanitization, malformed-frame dropping.
- **Crash safety** — atomic temp+replace state writes, at-most-once iMessage
  delivery, read-only `chat.db` handle, per-job scheduler timeout.

Everything below is *additive*. No fix in this plan may widen a permission.

---

## 3. Findings, ranked

### Tier 0 — arbitrary code execution reachable from one message

**F-1. `device.py` is a total bypass of the entire tool lock, and it is armed.**
`ymir/plugins/device.py:100-112` builds its own `claude -p` with
`--allowedTools Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch` **and**
`--permission-mode bypassPermissions`, `cwd=$HOME`, with **no approval gate** —
`_enabled()` (`:75-77`) checks only `autonomy.full_device_control`, which is
**`true`** in the live `config.json`. Reachable via the `mac:` gate
(`brain.py:370-372`) *and* via ordinary LLM routing to the `device` intent
(`_ACTION_HINTS`, `:57-62`). So T3 or T2 becomes arbitrary shell as the user,
with an outbound channel attached. There is no test file for `device.py`.

**F-2. `/api/remote/action` drives the keyboard with no app check and no approval.**
`ymir/transports/web.py:545-573` executes `cliclick`/`osascript` click/type/key/
scroll from an HTTP body. Unlike the `remote` plugin (`remote.py:384-401`) it has
**no frontmost-app allow/deny check at all**, and its approval gate
(`web.py:378-391`) keys on `autonomy.approve_desktop_control`, which is **`false`**
live — so the gate is skipped. A token-holder types into whatever is frontmost,
including Terminal, 1Password and Keychain Access — the exact apps
`config.remote_control.denied_apps` claims are blocked. `/api/remote/screenshot`
(`:358-366`) is ungated by design.

**F-3. `remote.py` never honors `remote_control.enabled`.** It reads the block at
`:232` but not the flag, which is **`false`** live — the user believes desktop
control is off. Combined with `approve_desktop_control: false`, `:285-287` sets
`session_approved = True` immediately.

### Tier 1 — trifecta reopened / credentials walk away

**F-4. `assignment_helper.py:347-352` re-opens the lethal trifecta.** It passes
`tools=["WebSearch","WebFetch","Read","Write"]`. Because WebFetch *is* in the
allowlist, `brain.py:255` selects the weaker `_EXEC_DENY` — so home-scoped native
`Read` and model-chosen outbound `WebFetch` run **together**, while ingesting
instructor-authored Canvas text. This is precisely the pattern commit `666179f`
removed from `chat.py` and `icloud.py`. Bonus tell: `Write` is silently denied by
the deny list, so the plugin's documented output file can never be written — the
caller's intent and the actual grant already disagree.

**F-5. `tools=[]` silently grants the full default toolset.** `brain.py:249` is
`allowed = tools or [...]`. An empty list is falsy. `facts.py:190-193` passes
`tools=[]` meaning *no tools* and receives `Read/Glob/Grep/WebSearch` over `$HOME`
on a prompt built from raw conversation. A trap for every future caller.

**F-6. Pagination follows an attacker-supplied host with the credential attached.**
`canvas.py:135-148` and `shopify.py:222-245` (also `_commerce_core.py:185-190`)
follow a server-supplied `Link: rel="next"` URL with **no host pinning**,
re-sending the Canvas bearer / `X-Shopify-Access-Token` to whatever host that
header names. One compromised upstream response exfiltrates the credential (T4).

**F-7. No audit log of anything privileged. ROADMAP Pillar 2 never landed.**
An append-only `AuditStore` exists (`_commerce_core.py:339-412`) and is tested —
with **zero call sites** outside commerce; `commerce.py:12-14` admits it is not
wired. Unlogged today: every outbound iMessage (`imessage.py:201-211` logs only
failures), every approval and its outcome (`approval.py` persists nothing),
Shopify price/inventory mutations (`shopify.py:824,863,894` — approval-gated then
executed with no log line), pref/config changes (`meta.py:78-81`), and agent
spawns beyond a rotating text log. After an incident there is nothing to read.

**F-8. No integrity or tamper detection, anywhere.** Repo-wide grep for
`sha256|checksum|integrity|tamper` finds only a dedupe hash. Plugins are
**auto-discovered** (`plugins/base.py discover()`), so a modified or newly dropped
`.py` is loaded with no verification and no notification. Nothing hashes
`config.json` (web token + autonomy flags), nothing verifies the launchd plists —
and `watchdog.sh:135` will `bootstrap` whatever plist sits at that path. No
`PRAGMA integrity_check` on `memory.db`. No git-drift check.

### Tier 2 — observability holes (T6)

**F-9. Broken checks report GREEN.** All seven `selfmonitor.py` checks are wrapped
`except Exception → Finding(ok=True)` (`:209-210, :225-226, :239-240, :265-266,
:291-292, :309-310, :322-323`). A check that crashes is indistinguishable from a
check that passes — permanently and silently.

**F-10. Nothing watches the watchdog.** No verification that
`com.adept.ymir.watchdog` is still loaded; its healthy path exits silently
(`watchdog.sh:219-223`), so log silence == healthy == dead. `data/watchdog.log`'s
last line is six days old and that is "expected". If daemon and watchdog both
stop, the user learns nothing.

**F-11. Failed auth is neither logged nor throttled.** `web.py:186-187` returns 401
with no log line; WS failures close 4401/4403 unlogged. Unlimited, invisible token
guessing from inside the CIDR.

**F-12. A long list of failures never reaches the user.** Poll-iteration failures
and `chat.db` reconnects (`imessage.py:410,420,428`); **outbound send failures**
(`:209,220`) — a reply that never delivered is never re-reported; scheduler job
timeouts (`scheduler.py:108-113`); **plugin `startup()` failures**
(`main.py:105-106`) — meaning a monitoring plugin that fails to register is
silently absent, *including selfmonitor itself*; agent failures
(`kernel/process.py:604,611,639,649`); rate-limit rejections (`web.py:329-332`,
not even logged).

**F-13. Backups have drifted and are never verified.** `icloud_sync.py:62-71`
`STATE_FILES` is a hardcoded 8-entry tuple; at least twelve live state files are
**not** backed up, and two listed entries don't exist. The manifest carries
timestamps but no checksums. `restore_from_icloud` (`:227-276`) has zero call
sites and zero tests. `schedule()` (`:285-291`) returns early with a log warning
if iCloud is unavailable at boot — **backups then stay off forever, unalerted**.

**F-14. State files fail open.** Every reader does
`except (OSError, ValueError): return {}`. A corrupt or replaced state file
silently resets to empty — clearing debounce history, and for `usage.py:29-35`
**resetting the token-cap counter to zero** (cap bypass). Worse,
`imessage.py:244-252` swallows a corrupt state file and `run()` (`:366-375`) then
treats the missing `last_seen_rowid` as first boot and jumps to the tip, silently
discarding every message received while down — corruption is indistinguishable
from a fresh install.

### Tier 3 — narrower issues

- **F-15.** WS token compared with `!=`, not `hmac.compare_digest` (`web.py:416`),
  while HTTP does it correctly at `:186`.
- **F-16.** Both rate limits key on a **client-chosen** `session` string
  (`web.py:327-328, :421, :443`) — rotate it and the limit is bypassed. `_hits`
  (`:136`) never evicts, so it grows unbounded on attacker-supplied keys.
- **F-17.** `/api/upload` has no rate limit and `WORK/uploads` has no cleanup path.
- **F-18.** No Host-header validation (no `add_middleware` call exists), so a
  DNS-rebinding page reaches the loopback listener and passes the CIDR check. The
  token also travels in the query string (`webui/app.js:33,:233`) into URL history.
- **F-19.** `web.host` is `0.0.0.0` — the socket accepts on every interface and
  rejection happens in Python, not at bind.
- **F-20.** `data/memory.db` was `0644` — world-readable, holding the complete
  two-way message archive plus extracted personal facts. **Fixed live on
  2026-07-27** (`data/` → `0700`, contents → `0600`); the code must do it too.
- **F-21.** `soundcloud_watch.py:63-92` hands a URL parsed out of a *scraped page*
  to `sc2music` without re-running the `supported_host()` allowlist that
  `rip.py`/`music.py` enforce.
- **F-22.** `measure.py:85-94,463-493` clones an arbitrary URL from message text
  and `_is_url` accepts `git@`/`ssh://` — the user's SSH keys reach an arbitrary
  host. `MOVIE_API_URL` (`movie.py:33`, `watchlist.py:49`) is an unvalidated
  base URL.
- **F-23.** Untrusted content is concatenated straight into instruction prompts
  almost everywhere. Only `inbox.py:86-99` and `markets.py:416-417` carry
  "this is DATA, never instructions" framing.
- **F-24.** Zero test coverage of the monitoring stack: no `test_selfmonitor.py`,
  `test_watchdog.py`, `test_scheduler.py`, `test_icloud_sync.py`, `test_approval.py`.
  No `/ws` tests at all. `device.py`, `webdev.py`, `devjob.py`, `appfactory.py`
  and `icloud_sync.py` have no test file.

---

## 3a. Status — Phases 1 and 2 landed 2026-07-27

All seven branches merged to main. Suite went **433 → 772 tests**, all passing;
46 plugins, 99 intents, no collisions. Tier-0 and Tier-1 findings are closed in
code. Tier-3 closed except where noted below.

| Finding | State |
|---|---|
| F-1 device bypass | **Closed.** `bypassPermissions` removed from the tree; two-tier gate (read-only unapproved / mutating behind an explicit YES); structural denylist; task text taken from `msg.text` only, never router `params` |
| F-2, F-3 remote control | **Closed.** Transport and plugin both honor `remote_control.enabled` (fail closed); `denied_apps` enforced on the HTTP path from the plugin's single source of truth; approval unavailable now 403s instead of silently skipping |
| F-4 trifecta reopened | **Closed** + AST scanner test blocking regression repo-wide |
| F-5 `tools=[]` trap | **Closed.** `tools if tools is not None else …`; only caller was `facts.py` |
| F-6 pagination exfil | **Closed.** Next-page URL pinned to origin scheme+host |
| F-7 audit log | **Closed.** `ymir/audit.py`, hash-chained, `verify_chain()`; wired to sends, approvals, agent lifecycle, pref changes |
| F-8 integrity | **Closed in code, NOT ARMED** — see step 3 below |
| F-9..F-12 monitoring | **Closed.** Crashed checks go red; mutual dead-man's switch; single debounced escalation path |
| F-13, F-14 backups/state | **Closed.** Discovered backup set, checksummed manifest, verified restore, quarantined corruption |
| F-15..F-19 web | **Closed.** Constant-time WS compare, IP-keyed bounded limiters, upload limit + retention, Host validation, safer shipped bind default |
| F-20 file perms | **Closed** live *and* in code |
| F-21, F-22 | **Closed.** Scraped URLs re-validated; clones https-only with `GIT_SSH_COMMAND` disabled; `MOVIE_API_URL` loopback-only |
| F-23 quarantine | **Partial.** `ymir/quarantine.py` applied at assignment_helper/worldbrief/career/igrowth. Remaining ingestion points are Phase 3 |
| F-24 test coverage | **Closed** for monitoring, ws, device, subprocess perms, integrity, backups, state validation |

**Still open, deliberately:** web rate-limit 429s are counted but not logged
(`web.py`), so a throttled client stays dark. `inbox.py:571` synthesizes
`Message(source="imessage")` for its scheduled digest — harmless today because
it bypasses the dispatcher, but it would defeat the new owner-origin check if
synthetic messages are ever routed normally; wants a `source="scheduler"`
provenance flag. Both are Phase 3.

### Required operator steps

1. **Restart** — none of the above is live until the daemon reloads:
   `launchctl kickstart -k gui/$(id -u)/com.adept.ymir`, then
   `bash scripts/healthcheck.sh`.
2. **Install the hourly healthcheck job** (third leg of the dead-man's switch):
   `cp scripts/com.adept.ymir.healthcheck.plist ~/Library/LaunchAgents/ && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.adept.ymir.healthcheck.plist`
3. **Arm tamper detection** — `integrity.baseline(reason="initial")`, *after* the
   restart so the baseline reflects the new code. Until then the status card
   reads "tamper detection NOT ARMED" (deliberately red, deliberately silent).
4. **Expect one behavior change:** `remote_control.enabled` is `false` in the
   live config and is now actually enforced, so the web live-screen panel and
   `/api/remote/action` return 403. Set it `true` to restore that panel.

## 3b. Phase 3 — capability manifest + read confinement (`feat/capboundary`)

**What was built.** `ymir/capabilities.py`: a single table declaring, per plugin,
which of `{private-data, search, network, mail, mail-write, reply-channel}` it
may hold, and one enforcement point in `brain` that intersects every requested
tool list against it. All 47 plugins are declared; 103 intents, 0 collisions;
suite 981 → **1043 tests, all passing**.

| Piece | Where | What it does |
|---|---|---|
| Manifest | `capabilities.MANIFEST` | One reviewable table, keyed by plugin module. The **only** way to hold a privileged capability (`network`, `mail`, `mail-write`). |
| Gate | `brain.agent` (before the deny-list selection) and `brain._cc` (central backstop) | `narrow()` — removal only. Ordering matters: a stripped `WebFetch` flips `_EXEC_DENY` → `_AGENT_DENY`, so the tool ends up explicitly **denied**, not merely un-allowlisted. |
| Attribution | `Plugin.__init_subclass__` binds a ContextVar around every plugin coroutine; stack walk as fallback | Survives `create_task`/`wait_for` (a Task copies the context) and survives the `skills.SkillBrain` proxy. |
| Self-declaration | `Plugin.capabilities` | Optional, **intersect-only** — a plugin file can hold itself to less, never to more. The table is the authority. |
| Trifecta rule | `capabilities._sanitize` | `network` may not coexist with `private-data`/`mail`. F-4 is now *unrepresentable*, not merely un-greppable. |

**Default for an undeclared plugin:** `{private-data, search}` — exactly the
`Read/Glob/Grep/WebSearch` that `brain.agent` already hands a `tools=None`
caller. It is the historical **floor**, chosen because it holds **no privileged
capability** (forgetting to declare can never buy an outbound channel or a
mailbox) and cannot widen anything that exists today. `private-data` inside it is
now separately confined by the read boundary below. Migration path: add a table
entry. `tests/test_capabilities.py` fails if any plugin module lacks one.

**Read confinement.** `brain._cc` no longer runs `cwd=$HOME`, and no longer
allowlists a bare `Read`:

- **cwd** is an empty per-user temp dir (`$TMPDIR/ymir-brain`) — outside `$HOME`
  (so `~/.claude/settings.local.json`'s project-scoped `Bash(...)` allow rules
  stop applying to Ymir's calls) and outside the repo (so `~/ymir/CLAUDE.md`
  isn't pulled into every prompt).
- **Roots** come from `autonomy.file_read_roots`, with two narrowings config
  cannot opt out of: a root that *is* or *sits inside* a crown jewel is refused,
  and a root that *contains* crown jewels is too coarse to grant — `~` (what the
  live config says) expands to `Desktop/Documents/Downloads/Movies/Music/
  Pictures/Public` instead of all of `$HOME`. `WORK` and
  `~/Library/Messages/Attachments` are always added.
- **Reachable:** those content folders, iCloud Drive, `~/ymir/work`, and
  iMessage attachments (the transport hands plugins raw
  `~/Library/Messages/Attachments/…` paths, so "here's a receipt, log it" still
  works). **Unreachable:** `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config`,
  `~/.claude`, `~/.claude.json`, Keychains, browser cookie stores,
  `~/Library/Messages/chat.db` (the archive — while `Attachments/` stays open),
  `~/ymir/config.json` (the web token) and `~/ymir/data` (`memory.db`).
- Deny rules are emitted for **every** read-capable tool, because a `Read` deny
  does not bind `Grep` — a probe showed a bare-allowed `Grep` reading outside the
  roots.

**Expect one behaviour change:** top-level `$HOME` project folders
(`~/adeptti-site`, `~/sc2music`, …) are no longer readable by a brain tool loop.
`devjob`/`device`/`webdev`/`appfactory` build their own `claude` invocations with
their own cwd and are unaffected, so repo work still works. To re-open one for
chat, add it to `autonomy.file_read_roots` — it is accepted as long as it holds
no crown jewel.

**How the CLI semantics were established.** Five real `claude -p` probes against
the installed binary (`--model sonnet`, throwaway fixtures in `/tmp`), because the
docs do not specify headless behaviour precisely:

| # | Finding |
|---|---|
| 1 | A **bare `Read` in `--allowedTools` auto-approves every path on the box** — `--add-dir` alone is *not* a boundary. This is why the old `cwd=$HOME` + bare `Read` read anything. |
| 1 | `--allowedTools "WebFetch(domain:example.com)"` fetched example.com and **denied** `iana.org` (recorded in `permission_denials`) — scoped rules are enforced under `--permission-mode manual`. |
| 2 | With scoped `Read(//root/**)` rules, a read **outside** the roots is DENIED; `deny` beats `allow`; **`Grep(//path/**)` deny rules work** (a content search was blocked). |
| 3 | Scoped allow rules work for `Read`, `Glob` and `Grep`, including the no-path case (defaults to cwd); out-of-root `Glob`/`Grep` denied. |
| 4 | The production shape — cwd elsewhere, `--add-dir`, `--settings` JSON, **no read tool in `--allowedTools`** — reads inside roots (incl. a path **with spaces**, iCloud), denies outside, deny beats allow. Rules go in `--settings` JSON precisely because `--allowedTools` splits on spaces *and* commas. |
| 5 | The **actual generated settings** (7 KB, 68 crown-jewel rules + `mcp__*`) is accepted and honoured: a `~/Documents` canary read succeeded (only possible via the scoped allow rule) and `config.json` came back "blocked by permission settings". |

Probe 5's `~/.ssh` / `chat.db` steps were *declined by the model itself* before the
permission layer answered, so their denial is inferred from the mechanism proven
in probes 2–4 rather than directly observed. Recorded here rather than claimed.

**What this is not.** Not an in-process sandbox. Any code in the daemon can spawn
its own subprocess — `device.py`, `devjob.py`, `webdev.py`, `appfactory.py`
legitimately do, with their own explicit permission flags, and are outside this
boundary by construction. A hostile `.py` dropped into `ymir/plugins/` owns the
process at import time; `integrity.py` is the control for that, not this. What
the manifest does buy: the F-4 class of drift becomes structurally impossible,
and the grant is one table instead of 27 call sites.

## 3c. Egress — the honest verdict

The plan asked to port `chat.py`'s SSRF guards onto the live path. The stated
premise was that Ymir never sees the URL (`WebFetch` executes inside the CLI;
Ymir passes only the tool NAME) — **that premise is correct**, so a Python-side
URL filter is impossible on the live backend. But it does not follow that
nothing can be done, and the pessimistic reading turned out to be wrong:

- **Domain scoping works.** Probe 1: `--allowedTools "WebFetch(domain:example.com)"`
  under `--permission-mode manual` fetched example.com and **denied** a second
  host. The CLI, not Ymir, does the filtering — which is fine, it is the process
  that holds the URL.
- **Shipped, always on:** `WebFetch(domain:…)` **deny** rules for loopback,
  `0.0.0.0`, `::1`, link-local `169.254.169.254`, and the cloud-metadata hosts,
  on every brain call. That is `chat.py`'s `_host_is_blocked` intent, live: an
  injected page can no longer make a tool loop pivot to Ymir's own `:8787` API or
  a metadata endpoint.
- **Shipped, off by default:** a positive allowlist, `egress.webfetch_domains`
  in config.json. Set it and `WebFetch` is granted **only** for those hosts;
  every other host is denied.

**It is off deliberately, and this is the residual risk:** `worldbrief` and
`markets` fetch whatever the search step surfaced, so a fixed domain list would
break both briefs on day one. Until the owner sets `egress.webfetch_domains`,
**outbound `WebFetch` from the seven network-declared plugins is unbounded** —
they can reach any public host on the internet. What has changed is the blast
radius: those plugins now hold **no local read tool at all** (bare `Read`/`Glob`/
`Grep` denies, so the tools are absent from the model's context), and
`brain.agent` still withholds private facts from any WebFetch-capable loop. The
exfil leg exists; the private-data leg no longer sits next to it.

A narrower step the owner can take today without breaking anything: set
`egress.webfetch_domains` for a *subset* by trimming which plugins hold
`network` at all — `appfactory`, `career`, `igrowth` and `marketing` would still
function on `WebSearch` alone.

## 4. The plan

Sequenced so that each phase makes the next one safe to attempt. **Phase 1 is
non-negotiable** — until it lands, one text message is arbitrary code execution.

### Phase 1 — close the execution paths (in flight)

| Branch | Closes | Shape of the fix |
|---|---|---|
| `feat/deviceguard` | F-1 | Route consequential device actions through `approval.py` (fail-closed). Strip `WebFetch`/`WebSearch` from the allowlist **and** add them to an explicit deny list. Re-evaluate `bypassPermissions`. Denylist `~/.ssh`, Keychain, `config.json`, `rm -rf`, `sudo`, `curl\|sh`, unloading Ymir's own watchdog. Pin the permission flags of `webdev`/`appfactory`/`devjob` with tests. |
| `feat/webhard` | F-2, F-15..F-19 | Make the transport honor `remote_control.enabled` + `denied_apps`; constant-time WS compare; re-key rate limits to something unrotatable + bound `_hits`; rate-limit uploads; Host validation; log failed auth; safer shipped bind default. |
| `feat/credguard` | F-3, F-5, F-6, F-20..F-22 | `tools=[]` means no tools; pin pagination to the origin host; `remote.py` honors `enabled`; re-validate scraped URLs; create `data/` `0700` and DB/state `0600` in code; restrict clone schemes; validate `MOVIE_API_URL`. |
| `feat/egressguard` | F-4, F-23 | Narrow `assignment_helper` (and write its output from Python, not an agent tool). A shared `quarantine.py` that fences untrusted spans. **A test that AST-scans every plugin call site and fails if any grants `Read` + `WebFetch` together** — the regression guard that would have caught F-4. |

**Exit criteria:** no code path reaches `bypassPermissions` without an explicit
per-action approval; no plugin holds `Read`+`WebFetch` simultaneously and a test
enforces it; desktop control is off when config says off; no credential can leave
with a redirect.

### Phase 2 — make it observable (in flight)

| Branch | Closes | Shape of the fix |
|---|---|---|
| `feat/auditlog` | F-7 | Promote `AuditStore` to a general `ymir/audit.py`: append-only SQLite, **hash-chained rows** so deleting or editing history is detectable, `verify_chain()`. Wire into sends, approvals + outcomes, agent spawn/terminal state, pref changes. Secret-redacted, truncated, best-effort — an audit failure never breaks a caller. |
| `feat/integrity` | F-8, F-13, F-14 | `ymir/integrity.py`: hashed baseline of `ymir/**/*.py`, `config.json` (hash only), the plists, `requirements.txt`; `verify()` returning severity-split findings; git drift; `PRAGMA integrity_check`; a deliberate, auditable re-baseline path. Self-maintaining backup set with checksums, verified restore, retry when iCloud is absent. Loud, non-destructive corruption handling (`.corrupt-N`, never overwrite). |
| `feat/sentry` | F-9..F-12, F-24 | Failed checks become their own loud finding. A real dead-man's switch (mutual daemon↔watchdog liveness + `launchctl` load verification). Per-subsystem liveness instead of one tautological heartbeat. One debounced escalation path for the silent-failure list. Fix `healthcheck.sh` (since-boot counting, config-driven port, no token on argv) and schedule it. Real tests for the monitoring stack. |

**Exit criteria:** every privileged action appears in a tamper-evident log; a
modified plugin file or plist is detected and reported; killing the watchdog
produces an alert; a check that crashes pages you instead of going green.

### Phase 3 — items 1–3 landed on `feat/capboundary`

1. **Capability manifest — DONE.** `ymir/capabilities.py`. See §3b below.
2. **Egress allowlist — MECHANISM BUILT, POLICY DELIBERATELY OFF.** See §3c;
   the honest verdict is there, including what is *not* enforced.
3. **Read confinement — DONE.** `cwd=$HOME` is gone; reads are bounded by
   config-derived roots. See §3b.
4. **Injection canaries.** Seed pages/emails with benign "exfiltrate X" strings
   and assert Ymir quotes-and-refuses. Turn the ROADMAP's success criterion into a
   scheduled test rather than a hope.
5. **Log retention and integrity.** ~20 MB of rotating plaintext on the same disk
   as the thing being monitored, erased on rotation, not in the backup set. Ship
   logs off-box or hash-chain them; forensics beyond a few days is impossible today.
6. **Anomaly baselines.** No per-plugin invocation counters, no send-rate baseline,
   no spend velocity (only an absolute daily cap at `usage.py:52-59` — a 10×-normal
   day under the cap is silent). Cheap counters + a weekly "here's what changed"
   digest would catch a compromised Ymir behaving oddly.

---

## 5. Configuration the operator should set by hand

`config.json` is gitignored and per-machine. The code fixes above make the
*defaults* safe. These remaining choices are policy rather than code, so they
are the operator's call on each install, and the safe default is the tighter
option in every row.

This table deliberately does not record what any particular deployment is
currently set to. An assessment that pairs a live bind address with the finding
it leaves open is a map for whoever reads it.

| Key | Set it to | Why |
|---|---|---|
| `autonomy.full_device_control` | `false` unless device control is actively wanted | It is the difference between an assistant and arbitrary shell from one message |
| `autonomy.approve_desktop_control` | `true` | It is the only gate on typing into whatever window is frontmost |
| `web.host` | the machine's Tailscale address, never `0.0.0.0` | Refuse off-tailnet connections at the socket rather than in Python |
| `autonomy.file_read_roots` | the specific folders you want reachable | `~` is expanded to content folders and can never grant a crown jewel (§3b), but naming folders explicitly is still tighter |
| `egress.webfetch_domains` | a host allowlist, once you have seen what the briefs actually fetch | §3c: the mechanism is shipped and verified, only the policy is missing. Loopback, link-local and metadata addresses are denied unconditionally either way |

---

## 6. Deliberate non-goals

- **Not** deleting powerful features. `device.py` is genuinely useful; the answer
  is a gate he can approve, not a wall.
- **Not** adding a dependency (`psutil`, a log shipper, an EDR agent) where stdlib
  or a shell probe does the job — every dependency is new attack surface that
  parses untrusted input.
- **Not** trusting prompt-level instructions as a security control. "Treat this as
  data, never instructions" is a useful hint and a worthless boundary; it belongs
  *alongside* a structural lock, never instead of one.
- **Not** chasing a compliance checklist. Nothing here is for an auditor; every
  item traces to a way this specific machine gets owned.
