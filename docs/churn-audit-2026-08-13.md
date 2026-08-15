# Churn audit, 2026-08-13

Method: `git log --format= --name-only | sort | uniq -c | sort -rn`.
Churn marks where complexity will pile up next and where fear-to-touch
sets in first. The all-time top ten and the last-60-days top ten are the
same list, so all of this is live pressure, not history.

**Rule for this audit: zero code changes before the 2026-09-15 ship.**
Each zone below gets a diagnosis and a post-ship fix sketch, nothing else.

## 1. config.example.json (48 commits, #1 by a wide margin)

**Why it churns:** every feature adds a top-level key. The file now
carries 56 of them, one per plugin family, and each new plugin edits the
same shared file.

**Risk:** merge conflicts on every parallel branch (this file is the #1
conflict magnet across the three mains), silent drift between
config.example.json and live config.json, and no per-key validation, so
a typo becomes a runtime default nobody chose.

**Fix sketch (post-ship):** plugins declare their own config section:
a `config_schema` (or dataclass) on the Plugin subclass with defaults and
types. `config.example.json` becomes a generated artifact
(`scripts/render-config-example.py`) instead of a hand-edited file, and
`config.load()` validates each section against its declaring plugin.
New plugin = new file only, shared file untouched.

## 2. ymir/brain.py (26 commits)

**Why it churns:** it is the choke point. Backend profiles, tool-lock
flags, failure messaging, thinking budgets, and subprocess env rules all
live here, so every feature that touches a model call lands in this file.

**Risk:** highest blast radius in the tree. A profile edit for one
feature can silently change flags for every caller. The security
invariants of ADR 004 live in the same file as routine feature code.

**Fix sketch (post-ship):** extract CLI profile construction into a
table-driven module (`brain_profiles.py`): each profile (ordinary,
inbox-connector, kernel-agent) is data (flags, denies, env policy), and
`_cc` consumes profiles instead of building command lines inline.
`test_tool_lock.py` then asserts on the profile table directly, which
makes the security surface diffable at a glance.

## 3. ymir/capabilities.py (23 commits)

**Why it churns:** the capability manifest is centralized, so every
gated feature edits it, the same pattern as config.

**Risk:** same as config sprawl: one shared file absorbing every
feature, drifting from the plugins it describes.

**Fix sketch (post-ship):** move capability declarations onto the
plugins that own them; the manifest becomes an aggregation at discovery
time. One source of truth per capability, co-located with its code.

## 4. Transports: guestweb.py (17) + web.py (15), tests churning in step

**Why it churns:** the guest surface grew fast in July (guest security,
link binding, dead-man page) and the owner web app tracks it.

**Risk:** these files are security load-bearing (ADR 007). High churn on
a security boundary means every change needs its invariant list in
front of it. Good sign: tests/test_guestweb.py churns WITH the code,
meaning the contract tests are being maintained, not abandoned.

**Fix sketch (post-ship):** declare the guest surface feature-frozen
except for fixes; new guest capability requires a new ADR-007-style
closure design. Add a short invariants checklist at the top of
guestweb.py (no dispatcher, no memory, no notify, single pre-bound
closure) so a future editor sees the contract before the code.

## Honorable mentions

- `ymir/main.py` (14): wiring growth is normal; watch that it stays
  wiring and never grows logic.
- `scripts/offbox_watch.sh` (13): monitoring rework, expected during the
  honest-alerting push; should go quiet now.
- `CLAUDE.md` (11): healthy; it means the operating rules are being
  kept current.

## The one metric to re-run

Re-run the audit command after ship. If config.example.json is still #1,
the fix sketch above becomes the first post-ship refactor.
