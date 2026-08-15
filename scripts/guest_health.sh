#!/bin/bash
# guest_health.sh — thin wrapper: run the python checker, print its report, and
# if it asks for an alert, iMessage the owner through the shared sender. All
# logic lives in the python so there is no fragile bash. See
# guest_health_check.py.
#   --notify   let the checker raise a (debounced) alert
#   env YMIR_GUEST_TEST=1          print the alert instead of sending it. The
#                                  checker sees the same variable and moves its
#                                  debounce stamp aside, so a documented test
#                                  run cannot silence real guest alerting. It
#                                  used to write the live stamp and buy six
#                                  hours of quiet with nothing sent.
#   env YMIR_NOTIFY_TEST_RESULT    in that test mode, what the simulated send
#                                  reports back (delivered, failed or hung)
#   env YMIR_DIR                   repo root (default: the Studio checkout)
#
# Exit status is the HEALTH verdict and nothing else:
#   0  every guest chat is healthy
#   1  at least one guest issue, or the guest surface is down
#   2  the checker produced no verdict, so health is UNKNOWN
# This file used to end on a bare osascript, so the job's exit status was the
# send's status and launchd reported failure on exactly the runs that had
# something to say. A send failure is now reported on its own line, on stderr,
# and leaves the debounce stamp unwritten so the next run retries. It never
# moves the health verdict.
set -u
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "${SELF_DIR}/lib/notify.sh"

DIR="${YMIR_DIR:-$(cd "${SELF_DIR}/.." && pwd)}"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="/usr/bin/python3"
CHECK="${SELF_DIR}/guest_health_check.py"

OUT="$("$PY" "$CHECK" "$DIR" "${1:-}" 2>&1)"
printf '%s\n' "$OUT" | grep -Ev '^(ALERT|RECOVERY|HEALTH)::'

# --------------------------------------------------------------------------- #
# Health verdict. Missing or non-numeric means the checker never reached its
# verdict, which is unknown and must not be reported as healthy.
# --------------------------------------------------------------------------- #

issues="$(printf '%s\n' "$OUT" | sed -n 's/^HEALTH:://p' | tail -1 | tr -d '[:space:]')"
case "$issues" in
  '') printf 'guest health UNKNOWN: the checker produced no verdict\n' >&2
      verdict=2 ;;
  *[!0-9]*) printf 'guest health UNKNOWN: unreadable verdict "%s"\n' "$issues" >&2
      verdict=2 ;;
  0) verdict=0 ;;
  *) verdict=1 ;;
esac

# --------------------------------------------------------------------------- #
# Alerting. Whatever happens below, the exit status stays the verdict above.
# --------------------------------------------------------------------------- #

KIND=""
MSG="$(printf '%s\n' "$OUT" | sed -n 's/^ALERT:://p')"
if [ -n "$MSG" ]; then
  KIND="alert"
else
  MSG="$(printf '%s\n' "$OUT" | sed -n 's/^RECOVERY:://p')"
  [ -n "$MSG" ] && KIND="recovery"
fi
[ -n "$KIND" ] || exit "$verdict"

if [ "${YMIR_GUEST_TEST:-0}" = "1" ]; then
  printf '[TEST] would iMessage owner: %s\n' "$MSG"
  RESULT="$(ymir_notify_simulate)"
else
  CHAT="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1]))["imessage"]["chat_identifier"])' "$DIR/config.json" 2>/dev/null)"
  case "$CHAT" in
    ""|PUT-*)
      printf 'no imessage.chat_identifier configured; alert NOT sent\n' >&2
      exit "$verdict"
      ;;
  esac
  RESULT="$(ymir_notify_send "$DIR" "$CHAT" "$MSG")"
fi
[ -n "$RESULT" ] || RESULT="unknown"

if [ "$RESULT" = "delivered" ]; then
  printf '%s delivered\n' "$KIND"
  # Only now does the debounce window start (or, on a recovery, end).
  if ! "$PY" "$CHECK" "$DIR" --record-delivery "$KIND"; then
    printf 'WARNING: %s delivered but the debounce stamp could not be updated\n' "$KIND" >&2
  fi
else
  printf '%s FAILED to send (%s), will retry next run\n' "$KIND" "$RESULT" >&2
fi

exit "$verdict"
