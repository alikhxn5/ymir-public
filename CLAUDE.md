# CLAUDE.md — Ymir

## Project Overview

This is a self-hosted AI assistant project. Primary stack: Python backend with
HTML/CSS/JS frontend. Verify deployment config before making changes.

Ymir is an always-on personal-assistant daemon (Python 3.14, asyncio) at
`~/ymir`. Three transports: **iMessage** (the configured self-chat, reads
chat.db), an owner-only **tailnet web app** (FastAPI on :8787), and a
token-protected **guest web app**. Plugins under `ymir/plugins/` are discovered
at boot and the count moves most weeks, so this file deliberately does not name
one: run the discovery check below. The README states the current figures and
`tests/test_readme_numbers.py` fails when they drift, which is the one place
worth keeping in sync. Successor to the earlier "Jarvis" assistant.

## Backend — Max-plan only (important)

Ymir runs ONLY on the user's Claude Max subscription via the headless
`claude -p` CLI — never the paid Anthropic API. `config.load()` hard-locks
`models.backend = "claude-code"` regardless of config.json. Consequences:
- The brain reaches Claude via `Brain._cc` → `claude -p` (auth from the Claude
  Code keychain login). `ANTHROPIC_API_KEY` is stripped from the subprocess env.
- Plugins must use `ctx.brain.chat` / `ctx.brain.agent` (Max-compatible), NOT
  the raw `ctx.brain._call` API tool loop (it raises on the cc backend).
- Authenticate by running `claude` interactively once and signing in to the
  intended Claude Code account. The daemon strips `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN` from every Claude CLI subprocess.
- **Live-testing plugins spends the user's Max quota** — each `claude -p` call
  takes ~60-90s. Batch/limit real runs; prefer offline/compile checks.

### Provider boundary (owner decision, 2026-07-30)

Ymir's runtime is Anthropic-controlled for now. Do not add an OpenAI or ChatGPT
model backend, API client, agent, connector, routing tier, fallback, or
deployment dependency. Codex may edit, review, and test the repository, but it
is not part of the running system. Keep the optional local Ollama routing tier
disabled unless the owner explicitly changes this decision.

The `openai-whisper` executable name in `voice.py` refers to an optional local
transcription CLI. It is not a ChatGPT model path and makes no OpenAI service
part of Ymir.

## Agent tool lock (security-critical — do not weaken)

`--allowedTools` is only an AUTO-APPROVE list: in headless `claude -p`, tools
NOT in it fall through to the CLI's default classifier, which will auto-run
"safe" Bash commands. So an allowlist alone is NOT a lock. `brain._cc` therefore
runs every `agent()`/`chat()` tool loop with `--permission-mode manual`
(deny-by-default) PLUS an explicit `--disallowedTools` deny list
(`_EXEC_DENY` = Bash/Write/Edit/… always; `_AGENT_DENY` adds WebFetch when the
caller didn't allowlist it). Autonomous **kernel agents** get read/research-only
`SAFE_TOOLS` (Read/Glob/Grep/WebSearch — no Bash, no WebFetch) so they cannot
run shell or make an arbitrary outbound request (lethal-trifecta closed); their
only channel to the user is the Kernel's report. Trusted plugin briefs
(markets/worldbrief) explicitly allowlist WebFetch and keep it. `tests/
test_tool_lock.py` guards this — never route agent calls around `brain.agent`
without the deny list + manual mode. (`device.py`/`devjob.py` build their own
`claude` invocations with their own explicit permission flags.)

Never add `--bare` to a Ymir CLI profile. In Claude Code 2.1.220 it disables
OAuth/keychain reads, while this machine is authenticated through claude.ai on
Max and `_subprocess_env` deliberately removes API credentials.

`Brain._cc` has two Anthropic-only runtime profiles:
- Ordinary calls use `--safe-mode --strict-mcp-config`, disable slash commands
  and session persistence, and retain the existing manual permission/settings
  locks. This keeps Max OAuth while excluding ambient CLAUDE.md, plugins,
  hooks, skills, and MCP servers.
- An inbox call that the capability manifest has narrowed to Gmail/Calendar
  MCP tools omits safe/bare/strict mode (the connectors are account-managed),
  loads no user/project/local settings, and disables slash commands and session
  persistence. The exact requested MCP tools remain the only auto-approved
  connector actions under manual permission mode. Other account-connector
  metadata may remain visible; do not treat visibility as authority, and move
  this profile to a dedicated managed MCP allow-policy before widening inbox.

## Architecture conventions

- Plugins subclass `Plugin` (see `ymir/plugins/base.py`): `intents`,
  `description` (one discriminating line for the LLM router), `async handle()`,
  optional `startup()` to register `ctx.scheduler` jobs.
- All blocking work (subprocess, file IO, network) goes through
  `ctx.tasks.run_sync`.
- Proactive/scheduled features: register jobs in `startup()`, notify via
  `ctx.notify(ctx.config.imessage.chat_identifier, Reply(...))`, and DEBOUNCE
  via an atomic (temp+replace) JSON state file in `DATA/` so they never spam.
- Every job body is best-effort: catch/log and return, never crash the loop.
- Config: top-level unknown keys land in `ctx.extras[...]`; add new blocks to
  `config.example.json`.

## Deployment / Testing

After fixing deployment bugs, run the full startup/health-check sequence to
catch cascading failures before declaring the fix complete.

Concretely, after any change:
1. Compile: `.venv/bin/python -m py_compile ymir/*.py ymir/transports/*.py ymir/plugins/*.py`
2. Discovery + no intent collisions: `.venv/bin/python -c "from ymir.plugins.base import discover; ..."`
3. Unit tests: `bash scripts/test.sh -q` — NOT a bare `unittest discover`.
   The runner points `YMIR_DATA_DIR` at a throwaway state root. Without it the
   suite writes the live checkout (`data/provider_health.json`,
   `data/route_shadow.jsonl`, `data/dealership/cache.json`, `work/`, and rows
   appended to the hash-chained `data/audit.sqlite3`), and `selfupdate.sh` runs
   it inside the production tree. `tests/test_isolation.py` fails loudly if the
   suite is ever started without the override.
4. Re-baseline integrity (so the tamper check doesn't alarm on your own
   deploy): `ymir.integrity.baseline(reason="deploy <sha>")` — the `/deploy`
   skill does this; never rebaseline outside a verified deploy.
5. Restart the live service: `launchctl kickstart -k gui/$(id -u)/com.adept.ymir`
6. Health-check the running system: heartbeat fresh (`~/ymir/.heartbeat`),
   scheduler jobs registered (grep `registered job` in `data/launchd.log`),
   `0` poll failures, no new tracebacks, `curl http://127.0.0.1:8787/` → 200.

The daemon runs under launchd (`~/Library/LaunchAgents/com.adept.ymir.plist`,
KeepAlive+RunAtLoad, `caffeinate` wrapper) plus a watchdog. `run.sh` exports a
PATH including `~/.local/bin` so `claude`/ffmpeg/etc. resolve under launchd.

Shortcuts: the **`/deploy` skill** runs the full build→restart→health sequence.
`bash scripts/healthcheck.sh` verifies the running system end-to-end (web UI,
API, auth, capabilities, plugin discovery, heartbeat, poll failures, new
errors) and exits non-zero on any failure. After this kind of fix, restart the
service, hit the health endpoint, and scan logs for any new errors before
moving on.

## Parallel development — the operator

`scripts/operator.sh` runs independent workstreams in SEPARATE git worktrees
(siblings under `../ymir-worktrees/`, gitignored), each on its own `feat/<name>`
branch with a symlinked `.venv` and copied `config.json`. One worktree == one
workstream == one branch == one agent. This is the "operator" pattern: isolated
workspaces, no interference, and each agent runs in a fresh context.

- `operator.sh new <name>` — create the worktree + branch, provision venv/config
- `operator.sh list` / `status <name>` — inspect
- `operator.sh land <name>` — merge `feat/<name>` into main
- `operator.sh rm <name>` — remove the worktree (branch kept)

Launch one Claude agent per worktree with its `cwd` set to that dir. Agents that
MODIFY files must be isolated this way; read-only research/review agents don't
need a worktree. After an agent lands its branch, run `/deploy` from main.

## Workflow conventions

- **Commit after each verified-working feature** with a clear message. The repo
  is git-tracked (`.gitignore` excludes config.json, data/, work/, .venv,
  .heartbeat — never commit secrets or personal data).
- A **PostToolUse ruff hook** (`.claude/settings.json`) auto-lints edited `.py`
  files (best-effort, never blocks the edit).

## Audio / Music Features

For audio/beat generation features, define concrete quality criteria upfront
(tempo, rhythm variation, genre reference) and validate output against them
before iterating.

The `studio` plugin synthesizes beats headlessly (numpy drum synthesis +
fluidsynth melodic + ffmpeg mastering to -14 LUFS) — no DAW needed; GarageBand
is a MIDI-handoff option only. When emulating an artist, produce ORIGINAL work
in the STYLE (tempo/key/groove aren't copyrightable) — never clone a specific
recording. Lesson learned: "sounds like elevator music" = no rhythm; program
real trap patterns (syncopated kick locked to a gliding 808, snare on beat 3
half-time, mixed-resolution hi-hats with triplet/32nd rolls, swing).
