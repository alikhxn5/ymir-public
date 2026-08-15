#!/usr/bin/env bash
# selfupdate.sh — pull main from origin, verify OFFLINE, restart, health-check,
# and roll back on any failure.
#
# Run DETACHED (start_new_session) by ymir/plugins/selfupdate.py, because step 4
# restarts the very daemon that launched it — a blocking child would be killed
# mid-update.
#
# Ordering is the whole safety argument: nothing touches the running service
# until the new code has already compiled and passed its tests on disk. A bad
# commit therefore costs zero downtime.
#
# Usage:
#   bash scripts/selfupdate.sh [expected_origin_sha]
#     expected_origin_sha  optional. When given, the run aborts unless
#                          origin/main is EXACTLY that commit — so the code
#                          that lands is the code the owner approved, even if
#                          the remote moved in between.
#
# Env:
#   YMIR_SELFUPDATE_TEST=1   echo instead of iMessage; skip launchctl+healthcheck
#   YMIR_SELFUPDATE_VERIFY   override the verify command (tests inject "false")

set -uo pipefail

# Repo root is derived from THIS FILE's own location — never from $PWD, never
# from a hardcoded path (run.sh/healthcheck.sh hardcode the Mac Studio path and
# would be wrong on any other checkout), and never from an argument.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR" || exit 1

TEST_MODE="${YMIR_SELFUPDATE_TEST:-0}"
EXPECT="${1:-}"
STATE="$DIR/data/selfupdate_state.json"
LABEL="com.adept.ymir"
LOG="$DIR/data/selfupdate.log"
PY="$DIR/.venv/bin/python"
FROM=""
TO=""

mkdir -p "$DIR/data"

log() { printf '%s selfupdate: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$LOG"; }

cfg() {  # cfg <block> <key> — read config.json without needing python on PATH
  local py="$PY"
  [ -x "$py" ] || py="$(command -v python3 || echo /usr/bin/python3)"
  "$py" -c "
import json
try:
    d = json.load(open('$DIR/config.json'))
    print(d.get('$1', {}).get('$2', '') or '')
except Exception:
    print('')
" 2>/dev/null || echo ""
}

notify() {
  # One-shot osascript to Messages.app — the same mechanism healthcheck.sh
  # (send_imsg) and watchdog.sh use, and the only one that still works while
  # the daemon it is reporting on is down.
  body="$1"
  if [ "$TEST_MODE" = "1" ]; then printf '[TEST] would iMessage: %s\n' "$body"; return 0; fi
  chat_id="$(cfg imessage chat_identifier)"
  case "$chat_id" in ""|PUT-*) return 0 ;; esac
  /usr/bin/osascript \
    -e 'on run {tgt, msg}' \
    -e '  tell application "Messages"' \
    -e '    set svc to 1st service whose service type = iMessage' \
    -e '    set buddy to participant tgt of svc' \
    -e '    send msg to buddy' \
    -e '  end tell' \
    -e 'end run' \
    "$chat_id" "$body" >/dev/null 2>&1
}

write_state() {  # write_state <status> <from> <to> <detail>
  mkdir -p "$DIR/data"
  tmp="$STATE.tmp.$$"
  printf '{"status":"%s","from":"%s","to":"%s","detail":"%s","ts":%s}\n' \
    "$1" "$2" "$3" "$(printf '%s' "$4" | tr -d '"\\' | tr '\n' ' ')" "$(date +%s)" > "$tmp"
  mv -f "$tmp" "$STATE"        # atomic within the same filesystem
}

fail() {
  log "ABORT: $*"
  write_state aborted "$FROM" "$TO" "$*"
  notify "⚠️ Ymir self-update aborted: $*"
  exit 1
}

# 1) refuse on a dirty tree — an update must never eat local work.
#    Tracked modifications only: a fast-forward cannot delete an untracked
#    file, and if an incoming file WOULD clobber one, git refuses the merge
#    itself and step 2 aborts.
[ -n "$(git status --porcelain --untracked-files=no)" ] \
  && fail "worktree is dirty; commit or stash first"

FROM="$(git rev-parse HEAD)"
git fetch --quiet origin main || fail "git fetch failed"
TO="$(git rev-parse origin/main)"
[ "$FROM" = "$TO" ] && { log "already up to date at ${FROM:0:8}"; exit 0; }
[ -n "$EXPECT" ] && [ "$EXPECT" != "$TO" ] \
  && fail "origin/main moved since approval (approved ${EXPECT:0:8}, now ${TO:0:8})"

# 2) fast-forward ONLY — never rebase, never force, never resolve a divergence
git merge --ff-only --quiet origin/main 2>>"$LOG" \
  || fail "cannot fast-forward (history diverged) — resolve by hand"
write_state pending_verify "$FROM" "$TO" "merged, verifying"
log "merged ${FROM:0:8} -> ${TO:0:8}"

rollback() {
  log "rolling back to ${FROM:0:8}"
  git reset --hard --quiet "$FROM"
  write_state rolled_back "$FROM" "$TO" "$1"
  notify "⚠️ Ymir self-update rolled back to ${FROM:0:8} — $1"
  exit 1
}

# 3) verify OFFLINE, before the service is touched at all
VERIFY="${YMIR_SELFUPDATE_VERIFY:-}"
if [ -z "$VERIFY" ]; then
  # scripts/test.sh runs the suite against a throwaway YMIR_DATA_DIR. Never
  # call `unittest discover` directly here: this runs inside the production
  # checkout, and an unisolated suite writes data/ and work/ at the exact
  # moment the service is being replaced.
  VERIFY="$PY -m py_compile ymir/*.py ymir/kernel/*.py ymir/transports/*.py ymir/plugins/*.py && YMIR_PY='$PY' bash scripts/test.sh -q"
fi
log "verifying: $VERIFY"
if ! bash -c "cd '$DIR' && $VERIFY" >>"$LOG" 2>&1; then
  rollback "verification failed (see data/selfupdate.log) — service never restarted"
fi
log "verification passed"

if [ "$TEST_MODE" = "1" ]; then
  write_state pending_verify "$FROM" "$TO" "test mode: stopped before restart"
  log "test mode — not restarting"
  exit 0
fi

# 4) restart, then health-check the RUNNING system
write_state restarting "$FROM" "$TO" "kickstarting $LABEL"
/bin/launchctl kickstart -k "gui/$(id -u)/$LABEL" >>"$LOG" 2>&1 \
  || rollback "launchctl kickstart failed"
sleep 25   # let boot settle before judging health

if ! YMIR_DIR="$DIR" bash "$DIR/scripts/healthcheck.sh" >>"$LOG" 2>&1; then
  git reset --hard --quiet "$FROM"
  /bin/launchctl kickstart -k "gui/$(id -u)/$LABEL" >>"$LOG" 2>&1
  write_state rolled_back "$FROM" "$TO" "healthcheck failed after restart"
  notify "⚠️ Ymir self-update failed its healthcheck — rolled back to ${FROM:0:8} and restarted."
  exit 1
fi

# 5) success. The BOOTED daemon reports it (plugin startup reads this state),
#    because this script cannot know the daemon is stable after it exits.
write_state updated "$FROM" "$TO" "healthy"
log "updated ${FROM:0:8} -> ${TO:0:8}, healthy"
exit 0
