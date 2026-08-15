#!/bin/bash
# healthcheck.sh — verify the running Ymir daemon end to end.
# Exits 0 if all checks pass, 1 otherwise. Used by the /deploy skill, run on a
# schedule by com.adept.ymir.healthcheck (see scripts/*.plist), and safe to run
# any time.
#
# Modes / env:
#   --notify                 on failure, iMessage the owner (debounced via
#                            data/.healthcheck-alert, default 6h cooldown;
#                            suppressed if the watchdog DELIVERED an alert
#                            <1h ago so the same outage never buzzes twice).
#                            On recovery, sends one "all clear" and clears the
#                            stamp. Every stamp here is written only after a
#                            confirmed delivery AND read only when it records
#                            one, so neither an undelivered page nor a legacy
#                            bare-epoch stamp can buy six hours of silence.
#   YMIR_DIR                 repo root (default: derived from this script's
#                            own location, i.e. the checkout it ships in)
#   YMIR_HC_OFFLINE=1        skip web/API/plugin-discovery checks (no server /
#                            no venv needed — used by unit tests)
#   YMIR_HC_SKIP_LAUNCHD=1   skip launchctl introspection (unit tests)
#   YMIR_HEALTHCHECK_TEST=1  echo instead of sending iMessages, and move both
#                            debounce stamps aside so a mode documented as
#                            "echo instead of send" cannot silence real paging
#   YMIR_HC_ALERT_EVERY_S    notify cooldown seconds (default 21600)
#   YMIR_HC_ERROR_WINDOW_S   rolling log incident window (default 3600)
#   YMIR_HC_ICLOUD_MAX_AGE_S maximum backup-manifest age (default 28800)
#   YMIR_NOTIFY_TEST_RESULT  in test mode, what the simulated send reports
#                            back (delivered, failed or hung)
set -u
# The shared sender. Sourced from this script's own directory, never from
# YMIR_DIR, because the tests point YMIR_DIR at a throwaway tree.
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/notify.sh"
# Default repo root = the checkout this script lives in (scripts/..), so the
# health check follows the repo wherever it sits. YMIR_DIR still wins, which is
# how the unit tests point it at a throwaway tree.
DIR="${YMIR_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
cd "$DIR" || exit 1   # plugin-discovery check imports the ymir package from cwd
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3 || echo /usr/bin/python3)"
OFFLINE="${YMIR_HC_OFFLINE:-0}"
SKIP_LAUNCHD="${YMIR_HC_SKIP_LAUNCHD:-0}"
TEST_MODE="${YMIR_HEALTHCHECK_TEST:-0}"
NOTIFY=0
[ "${1:-}" = "--notify" ] && NOTIFY=1
ALERT_EVERY_S="${YMIR_HC_ALERT_EVERY_S:-21600}"
ERROR_WINDOW_S="${YMIR_HC_ERROR_WINDOW_S:-3600}"
ICLOUD_MAX_AGE_S="${YMIR_HC_ICLOUD_MAX_AGE_S:-28800}"
case "$ERROR_WINDOW_S" in ''|*[!0-9]*) ERROR_WINDOW_S=3600 ;; esac
case "$ICLOUD_MAX_AGE_S" in ''|*[!0-9]*) ICLOUD_MAX_AGE_S=28800 ;; esac
HC_STAMP="$DIR/data/.healthcheck-alert"
WD_STAMP="$DIR/data/.watchdog-alert"
# Test mode gets its own pair of stamps. YMIR_HEALTHCHECK_TEST=1 is documented
# as "echo instead of sending", and it used to write the LIVE stamp anyway, so
# one documented test run against the real checkout bought six hours of silence
# for a page that only ever reached a terminal. Both files are still written,
# read and cleared here exactly as in production, under names production never
# reads, so the stamp discipline stays covered while the live files are safe.
if [ "$TEST_MODE" = "1" ]; then
  HC_STAMP="${HC_STAMP}.test"
  WD_STAMP="${WD_STAMP}.test"
fi
WD_LIVENESS="$DIR/data/.watchdog-liveness"
WATCHDOG_STALE_S=1200   # watchdog runs every 300s; 4 missed runs == dead
fails=0
degraded=0
failed_names=""
degraded_names=""
ok()   { printf "  ✓ %s\n" "$1"; }
bad()  { printf "  ✗ %s\n" "$1"; fails=$((fails+1)); failed_names="${failed_names}${failed_names:+; }$1"; }
warn() { printf "  ⚠ %s\n" "$1"; degraded=$((degraded+1)); degraded_names="${degraded_names}${degraded_names:+; }$1"; }

cfg() {
  # cfg <key> [<key> ...] — print a nested value from config.json, or nothing.
  "$PY" -c '
import json, sys
try:
    v = json.load(open(sys.argv[1]))
    for k in sys.argv[2:]:
        v = v[k]
    print(v)
except Exception:
    pass' "$DIR/config.json" "$@" 2>/dev/null
}

# Host AND port come from config (the watchdog already did this; healthcheck
# used to hardcode 8787 and drift). The host was left hardcoded when the port
# was fixed, which is the same bug one line over: web.host is bound to this
# machine's Tailscale address so the UI reaches the phone but not café Wi-Fi,
# the daemon therefore never listens on loopback, and all four core HTTP
# checks returned 000 on a perfectly healthy daemon. Token stays out of every
# argv: curl reads the Authorization header via -K from stdin, so `ps` never
# shows it.
PORT="$(cfg web port)"
[ -n "$PORT" ] || PORT=8787
HOSTADDR="$(cfg web host)"
[ -n "$HOSTADDR" ] || HOSTADDR=127.0.0.1
BASE="http://${HOSTADDR}:${PORT}"
TOKEN="$(cfg web token)"

code_for() { # code_for <url>  (no auth)
  curl -s -o /dev/null -w "%{http_code}" -m 10 "$1"
}
auth_code_for() { # auth_code_for <url>  (bearer token via stdin config)
  curl -s -o /dev/null -w "%{http_code}" -m 10 -K - "$1" <<EOF
header = "Authorization: Bearer ${TOKEN}"
EOF
}

echo "=== Ymir health check ==="

if [ "$OFFLINE" != "1" ]; then
  # 1. web UI (static shell, CIDR-gated, no token)
  code=$(code_for "$BASE/")
  [ "$code" = "200" ] && ok "web UI serving (200)" || bad "web UI returned $code"

  # 2. API status (token-gated)
  code=$(auth_code_for "$BASE/api/status")
  [ "$code" = "200" ] && ok "/api/status (200)" || bad "/api/status returned $code"

  # 3. auth actually enforced (no token must be 401)
  code=$(code_for "$BASE/api/status")
  [ "$code" = "401" ] && ok "auth enforced (401 without token)" || bad "no-token /api/status returned $code (want 401)"

  # 4. capabilities endpoint
  code=$(auth_code_for "$BASE/api/capabilities")
  [ "$code" = "200" ] && ok "/api/capabilities (200)" || bad "/api/capabilities returned $code"

  # 5. plugin discovery: all import, no intent collisions, chat fallback present
  "$PY" -c "
import sys
from ymir.plugins.base import discover
ps = discover()
n_int = sum(len(p.intents) for p in ps)
uniq = len(set(i for p in ps for i in p.intents))
assert n_int == uniq, 'intent collision'
assert 'chat' in {i for p in ps for i in p.intents}, 'no chat fallback'
print('  plugins:', len(ps))
" 2>/dev/null && ok "plugin discovery clean (no collisions, chat present)" || bad "plugin discovery failed"

  # Tailnet edge: check only the configured *.ts.net HTTPS host, without a
  # bearer token. This verifies Tailscale routing + TLS + Ymir's CIDR/host gate
  # while keeping the private API credential out of the request.
  TAIL_HOST=$("$PY" -c '
import json, sys
try:
    hosts = json.load(open(sys.argv[1])).get("web", {}).get("allowed_hosts", [])
    print(next((h for h in hosts if isinstance(h, str) and h.endswith(".ts.net")), ""))
except Exception:
    pass' "$DIR/config.json" 2>/dev/null)
  if [ -n "$TAIL_HOST" ]; then
    code=$(code_for "https://${TAIL_HOST}/")
    [ "$code" = "200" ] && ok "tailnet HTTPS edge serving (200)" || warn "tailnet HTTPS edge unavailable ($code)"
  else
    warn "tailnet HTTPS edge not configured"
  fi

  # iCloud bridge: freshness is dependency health. A stale/unavailable cloud
  # mirror should be visible, but it must not claim the daemon itself is down.
  ICLOUD_MANIFEST="${YMIR_ICLOUD_MANIFEST:-$HOME/Library/Mobile Documents/com~apple~CloudDocs/Ymir/backup/manifest.json}"
  icloud_state=$("$PY" - "$ICLOUD_MANIFEST" "$ICLOUD_MAX_AGE_S" <<'PY' 2>/dev/null
import json, os, sys, time
path, max_age = sys.argv[1], float(sys.argv[2])
try:
    data = json.load(open(path))
    generated = float(data.get("generated_ts") or os.path.getmtime(path))
    age = max(0, int(time.time() - generated))
    if data.get("errors"):
        print("errors", age)
    elif age > max_age:
        print("stale", age)
    else:
        print("ok", age)
except FileNotFoundError:
    print("missing", 0)
except Exception:
    print("invalid", 0)
PY
)
  set -- $icloud_state
  case "${1:-invalid}" in
    ok) ok "iCloud backup fresh (${2:-0}s)" ;;
    stale) warn "iCloud backup stale (${2:-0}s)" ;;
    errors) warn "iCloud backup manifest reports errors" ;;
    missing) warn "iCloud backup manifest missing" ;;
    *) warn "iCloud backup manifest unreadable" ;;
  esac
fi

# 6. heartbeat freshness (< 60s)
age=$("$PY" -c "import os,time;print(int(time.time()-os.path.getmtime('$DIR/.heartbeat')))" 2>/dev/null || echo 9999)
[ "$age" -lt 60 ] && ok "heartbeat fresh (${age}s)" || bad "heartbeat stale (${age}s)"

# 7. no poll failures + no recent core incidents. Scope to both the last boot
# and a rolling window, count only the structured E/C record (never its
# traceback lines), and de-duplicate identical signatures. Historical noise no
# longer poisons health until restart and one exception no longer counts twice.
pollf=$(awk '/ymir starting/{c=0} /poll iteration failed/{c++} END{print c+0}' "$DIR/data/launchd.log" 2>/dev/null || echo 0)
[ "$pollf" = "0" ] && ok "0 poll failures since boot" || bad "$pollf poll failures since boot"
incident_counts=$("$PY" - "$DIR/data/launchd.log" "$ERROR_WINDOW_S" <<'PY' 2>/dev/null
import datetime as dt
import re
import sys
import time

path, window = sys.argv[1], float(sys.argv[2])
try:
    lines = open(path, errors="replace").read().splitlines()
except OSError:
    lines = []
boot = 0
for i, line in enumerate(lines):
    if "ymir starting" in line:
        boot = i + 1
cutoff = time.time() - max(60.0, window)
core = set()
dependency = set()
pattern = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ([EC]) ([^ ]+) \| (.*)$"
)
record_start = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ [A-Z] ")
for index, line in enumerate(lines[boot:], start=boot):
    match = pattern.match(line)
    if not match:
        continue
    try:
        stamp = dt.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        continue
    if stamp < cutoff:
        continue
    logger, message = match.group(3), match.group(4)
    if "poll iteration failed" in message:
        continue  # already represented by the dedicated transport check
    signature = (logger, message)
    # A plugin may log a friendly top-level error and attach BrainError only in
    # its traceback. Inspect that bounded record body for classification, but
    # never count its individual stack lines as additional incidents.
    tail = []
    for following in lines[index + 1:index + 50]:
        if record_start.match(following):
            break
        tail.append(following)
    trace = "\n".join(tail)
    is_provider = (
        logger.startswith("ymir.provider")
        or "ymir.brain.BrainError:" in trace
        or "ymir.brain.BrainUnavailable:" in trace
        or "ymir.brain.BrainTimeout:" in trace
    )
    if is_provider:
        dependency.add(signature)
    else:
        core.add(signature)
print(len(core), len(dependency))
PY
)
set -- $incident_counts
core_incidents="${1:-0}"
dependency_incidents="${2:-0}"
window_mins=$((ERROR_WINDOW_S / 60))
[ "$core_incidents" = "0" ] && ok "0 core incidents in last ${window_mins}m" || bad "$core_incidents core incident(s) in last ${window_mins}m"
[ "$dependency_incidents" = "0" ] || warn "$dependency_incidents dependency incident(s) in last ${window_mins}m"

# Claude's shared circuit snapshot is the canonical provider signal. Unknown
# means no call has sampled it yet; degraded includes a redacted category and
# retry time, while remaining a dependency warning rather than a core failure.
provider_state=$("$PY" - "$DIR/data/provider_health.json" <<'PY' 2>/dev/null
import json, sys, time
try:
    data = json.load(open(sys.argv[1]))
    status = str(data.get("status") or "unknown")
    category = str(data.get("category") or "unknown").replace(" ", "-")
    retry = max(0, int(float(data.get("retry_after") or 0) - time.time()))
    print(status, category, retry)
except Exception:
    print("unknown unknown 0")
PY
)
set -- $provider_state
case "${1:-unknown}" in
  healthy) ok "Claude provider healthy" ;;
  degraded) warn "Claude provider degraded (${2:-unknown}; retry in ${3:-0}s)" ;;
  *) ok "Claude provider not yet sampled" ;;
esac

# 8. watchdog liveness stamp (the dead-man's switch, third-party view)
if [ -f "$WD_LIVENESS" ]; then
  wd_ts=$(cat "$WD_LIVENESS" 2>/dev/null); case "$wd_ts" in ''|*[!0-9]*) wd_ts=0 ;; esac
  wd_age=$(( $(date +%s) - wd_ts ))
  [ "$wd_age" -le "$WATCHDOG_STALE_S" ] && ok "watchdog alive (stamp ${wd_age}s old)" || bad "watchdog stamp stale (${wd_age}s; runs every 300s)"
else
  bad "watchdog liveness stamp missing (watchdog dead or never ran)"
fi

# 9. both launchd jobs actually loaded
if [ "$SKIP_LAUNCHD" != "1" ]; then
  UID_NUM="$(id -u)"
  for label in com.adept.ymir com.adept.ymir.watchdog; do
    if /bin/launchctl print "gui/${UID_NUM}/${label}" >/dev/null 2>&1; then
      ok "launchd job ${label} loaded"
    else
      bad "launchd job ${label} NOT loaded"
    fi
  done
fi

if [ "$fails" -gt 0 ]; then
  summary="$fails CORE CHECK(S) FAILED ❌"
elif [ "$degraded" -gt 0 ]; then
  summary="CORE HEALTHY; $degraded DEPENDENCY CHECK(S) DEGRADED ⚠️"
else
  summary="ALL CHECKS PASS ✅"
fi
echo "=== $summary ==="

# --------------------------------------------------------------------------- #
# --notify: debounced escalation so a scheduled run can actually reach the
# user instead of exiting non-zero into a log nobody reads.
# --------------------------------------------------------------------------- #

NOTIFY_RESULT=""

send_imsg() {
  # Attempt one send. Sets NOTIFY_RESULT to delivered / failed / hung /
  # unconfigured and returns 0 ONLY on a confirmed delivery. The old version
  # discarded osascript's status and every caller assumed success.
  body="$1"
  chat_id="$(cfg imessage chat_identifier)"
  if [ "$TEST_MODE" = "1" ]; then
    printf '[TEST] would iMessage %s: %s\n' "${chat_id:-<unset>}" "$body"
    NOTIFY_RESULT="$(ymir_notify_simulate)"
    [ "$NOTIFY_RESULT" = "delivered" ]
    return
  fi
  case "$chat_id" in
    ""|PUT-*)
      NOTIFY_RESULT="unconfigured"
      return 1
      ;;
  esac
  NOTIFY_RESULT="$(ymir_notify_send "$DIR" "$chat_id" "$body")"
  rc=$?
  [ -n "$NOTIFY_RESULT" ] || NOTIFY_RESULT="unknown"
  [ "$rc" -eq 0 ] && [ "$NOTIFY_RESULT" = "delivered" ]
}

read_stamp_epoch() {
  # read_stamp_epoch <file>: field 1 of a stamp, or 0 if absent or garbled.
  epoch="$(head -1 "$1" 2>/dev/null | cut -d' ' -f1 | tr -d '[:space:]')"
  case "$epoch" in ''|*[!0-9]*) epoch=0 ;; esac
  printf '%s\n' "$epoch"
}

# What proves a delivery is defined once, in lib/notify.sh, as
# ymir_stamp_says_delivered. Both stamp readers below go through it so this
# script and watchdog.sh cannot drift on what a stamp is allowed to suppress.

if [ "$NOTIFY" = "1" ]; then
  now=$(date +%s)
  issues=$((fails + degraded))
  if [ "$issues" -gt 0 ]; then
    # Same-outage dedupe: if the watchdog DELIVERED a page within the last
    # hour, it already owns this incident, so do not double-page. Freshness
    # alone is not enough. This used to dedupe against an alerter that had
    # never delivered anything, which turned a silent watchdog into a silent
    # healthcheck as well. The watchdog now records "delivered" in its stamp
    # and only writes it after a confirmed send.
    #
    # The same rule now governs this script's OWN debounce. It used to compare
    # the epoch alone, so a legacy bare-epoch .healthcheck-alert (the Studio has
    # one on disk right now, written for a page that never arrived) went on
    # suppressing this check for six hours after the deploy that fixed it.
    wd_last="$(read_stamp_epoch "$WD_STAMP")"
    hc_last="$(read_stamp_epoch "$HC_STAMP")"
    if [ -f "$HC_STAMP" ] && ! ymir_stamp_says_delivered "$HC_STAMP"; then
      echo "notify: ignoring a healthcheck stamp that records no delivery"
    fi
    if [ $(( now - wd_last )) -lt 3600 ] && ymir_stamp_says_delivered "$WD_STAMP"; then
      echo "notify: suppressed (watchdog delivered an alert $(( now - wd_last ))s ago)"
    elif [ $(( now - hc_last )) -lt "$ALERT_EVERY_S" ] && ymir_stamp_says_delivered "$HC_STAMP"; then
      echo "notify: debounced ($(( now - hc_last ))s since last healthcheck alert)"
    else
      issue_names="${failed_names}${failed_names:+${degraded_names:+; }}${degraded_names}"
      if send_imsg "⚠️ Ymir healthcheck: ${fails} core failure(s), ${degraded} dependency warning(s): ${issue_names}"; then
        # Stamp only now, and record that it was delivered. The cooldown
        # starts when he was told, never when we merely tried.
        mkdir -p "$DIR/data"
        printf '%s delivered\n' "$now" > "$HC_STAMP" 2>/dev/null || true
        echo "notify: alert delivered"
      else
        echo "notify: alert FAILED to send (${NOTIFY_RESULT}), will retry next run"
      fi
    fi
  else
    if [ -f "$HC_STAMP" ]; then
      if ymir_stamp_says_delivered "$HC_STAMP"; then
        # The stamp is the record of the outage, so it survives until the all
        # clear is confirmed delivered. A failed all clear retries next run.
        if send_imsg "✅ Ymir healthcheck: all clear, every check passing again."; then
          rm -f "$HC_STAMP" 2>/dev/null || true
          echo "notify: recovery delivered"
        else
          echo "notify: recovery FAILED to send (${NOTIFY_RESULT}), will retry next run"
        fi
      else
        # Legacy stamp with no proof of delivery. He was never paged about the
        # outage it records, so an all clear would be the first he heard of
        # either half. Drop it instead, which also stops it debouncing the next
        # real page.
        rm -f "$HC_STAMP" 2>/dev/null || true
        echo "notify: cleared a stamp that recorded no delivery; no all clear sent, because he was never paged about it"
      fi
    fi
  fi
fi

# Dependency degradation is visible and notifiable but leaves exit 0. This
# prevents an upstream outage from triggering daemon rollback/restart loops.
exit $([ $fails -eq 0 ] && echo 0 || echo 1)
