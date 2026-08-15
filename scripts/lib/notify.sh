# notify.sh: the one honest way a shell script here sends an iMessage.
#
# Source it, never execute it:
#     . "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/notify.sh"
#
# Why this exists. Every shell alerter in this repo used to call
# `/usr/bin/osascript ... >/dev/null 2>&1`, throw away the exit status, log
# "alert sent" and write a debounce stamp. Between 2026-07-15 and 2026-08-04
# that path logged 205 sends and delivered zero of them. A denied send, a
# wedged Messages.app and a real delivery all looked identical.
#
# So this helper does three things the old call sites did not:
#   1. It sends through the ONE sender with a live delivery record,
#      ymir.transports.imessage.send_text_result under the repo's venv python.
#      That function is module level, needs no running daemon, already bounds
#      osascript at 30s, and writes an audit row to data/audit.sqlite3, which
#      is what makes a delivery claim checkable after the fact. It reports
#      ok / failed / hung, so the wedge keeps its own name all the way out to
#      the shell. Its bool sibling send_text collapses hung into False, which
#      would leave "hung" unreachable from here.
#   2. It bounds the whole call with a hard outer timeout. `timeout` does not
#      exist on macOS, so the bound is a perl alarm that survives exec. As of
#      2026-08-04 Messages' service enumeration can hang forever, so a send
#      that never returns is an expected state here, not a freak event.
#   3. It reports one machine-readable word on stdout and returns non-zero on
#      anything that is not a confirmed delivery.
#
# Contract:
#     ymir_notify_send <repo-root> <target> <body>
#       stdout : exactly one of  delivered | failed | hung
#       return : 0 only for delivered
#       stderr : every diagnostic, so stdout stays parseable
#
#     ymir_notify_simulate
#       stdout/return as above, for the calling scripts' own test modes. No
#       message is sent. Result comes from YMIR_NOTIFY_TEST_RESULT so a test
#       can drive the failed and hung branches without a real send.
#
#     ymir_stamp_says_delivered <stamp-file>
#       return : 0 only when the stamp records a confirmed delivery. One
#       definition of what a debounce stamp has to say before it is allowed to
#       silence anything.
#
# hung is its own state. It means the send may or may not have gone out and we
# do not know which. Callers must treat it exactly like failed: no debounce
# stamp, retry next run. An unknown is never a pass.
#
# Env:
#   YMIR_NOTIFY_TIMEOUT_S   outer bound in seconds (default 45). It sits past
#                           send_text_result's own 30s osascript timeout, so in
#                           the ordinary wedge the inner bound fires first and
#                           reports hung with a reason. This one is the backstop
#                           for a hang the inner bound cannot see: the import,
#                           the interpreter itself, or a python that never
#                           reaches the send.
#   YMIR_NOTIFY_SENDER      test seam: run this command instead of the venv
#                           python, called as `<sender> <target> <body>` and
#                           read with the same exit-code contract below
#   YMIR_NOTIFY_TEST_RESULT result ymir_notify_simulate reports (default
#                           delivered)
#
# Sender exit-code contract:
#   0    the sender confirmed the message went out                -> delivered
#   3    the sender reported hung (osascript never came back)      -> hung
#   142  killed by the outer alarm (128 + SIGALRM)                 -> hung
#   any other code                                                 -> failed

YMIR_NOTIFY_TIMEOUT_S="${YMIR_NOTIFY_TIMEOUT_S:-45}"
case "$YMIR_NOTIFY_TIMEOUT_S" in ''|*[!0-9]*) YMIR_NOTIFY_TIMEOUT_S=45 ;; esac

# The sanctioned sender, as a program passed to `python -c`. Target and body
# travel as argv, so a newline, a quote or an emoji in the body cannot break
# out of the quoting the way a shell-interpolated AppleScript literal can.
#
# send_text_result, not send_text. send_text returns a plain bool, and this
# branch made it return False for a wedge instead of raising TimeoutExpired.
# Reading that bool would have collapsed hung into failed and made exit 3
# unreachable from every shell alerter, leaving "hung" a state only a test stub
# could produce. The status word comes from the sender itself now.
_YMIR_NOTIFY_PY_PROG='
import sys

try:
    from ymir.transports.imessage import SEND_HUNG, send_text_result
except Exception as exc:
    sys.stderr.write("notify: cannot import send_text_result: %s: %s\n"
                     % (type(exc).__name__, exc))
    raise SystemExit(4)

try:
    result = send_text_result(sys.argv[1], sys.argv[2])
except Exception as exc:
    # send_text_result absorbs the timeout and re-raises everything else
    # unchanged (OSError, a missing osascript). Those are broken-environment
    # faults, so they are failed and not hung.
    sys.stderr.write("notify: send_text_result raised %s: %s\n"
                     % (type(exc).__name__, exc))
    raise SystemExit(2)

if result.ok:
    raise SystemExit(0)

sys.stderr.write("notify: sender reported %s\n" % (result,))
raise SystemExit(3 if result.status == SEND_HUNG else 1)
'

_ymir_notify_classify() {
  # _ymir_notify_classify <exit-code>: print the result word for a sender rc.
  case "$1" in
    0)   printf 'delivered\n' ;;
    3)   printf 'hung\n' ;;
    142) printf 'hung\n' ;;
    *)   printf 'failed\n' ;;
  esac
}

ymir_notify_send() {
  # ymir_notify_send <repo-root> <target> <body>
  local root="${1:-}" target="${2:-}" body="${3:-}"
  local rc=0 result=""

  if [ -z "$target" ]; then
    printf 'notify: no target given, nothing sent\n' >&2
    printf 'failed\n'
    return 1
  fi

  if [ -n "${YMIR_NOTIFY_SENDER:-}" ]; then
    # Test seam. Output goes to stderr so only our result word is on stdout.
    /usr/bin/perl -e 'alarm shift; exec @ARGV or die "exec failed: $!\n"' \
      "$YMIR_NOTIFY_TIMEOUT_S" "$YMIR_NOTIFY_SENDER" "$target" "$body" >&2
    rc=$?
  else
    local py="${root}/.venv/bin/python"
    if [ ! -x "$py" ]; then
      # No fallback to /usr/bin/python3 on purpose. The TCC Automation grant
      # is path-pinned to the venv interpreter, so another python would fail
      # in a way that looks like a Messages problem. Say what is actually
      # wrong instead.
      printf 'notify: %s is missing or not executable, no sanctioned sender available\n' "$py" >&2
      printf 'failed\n'
      return 1
    fi
    # cd into the root because the ymir package is not installed into the
    # venv, it is imported from the checkout. Subshell so the caller's cwd is
    # untouched.
    (
      cd "$root" 2>/dev/null || exit 5
      exec /usr/bin/perl -e 'alarm shift; exec @ARGV or die "exec failed: $!\n"' \
        "$YMIR_NOTIFY_TIMEOUT_S" "$py" -c "$_YMIR_NOTIFY_PY_PROG" "$target" "$body"
    ) >&2
    rc=$?
  fi

  result="$(_ymir_notify_classify "$rc")"
  [ "$result" = "delivered" ] || printf 'notify: send %s (exit %s)\n' "$result" "$rc" >&2
  printf '%s\n' "$result"
  [ "$result" = "delivered" ]
}

ymir_stamp_says_delivered() {
  # ymir_stamp_says_delivered <file>: true only when the debounce stamp records
  # a CONFIRMED delivery, i.e. "<epoch> delivered".
  #
  # It lives here because this file is what defines the word "delivered", and
  # every alerter that suppresses a page on the strength of a stamp has to
  # agree on what proves one. The old format was a bare epoch written whether
  # or not anything went out, so a bare epoch is not evidence of anything and
  # answers no. Unknown is never treated as a pass, which on this path means an
  # unproven stamp buys no silence and the next run pages again.
  [ -f "$1" ] || return 1
  grep -q '[[:space:]]delivered' "$1" 2>/dev/null
}

ymir_notify_simulate() {
  # Test-mode stand-in. Sends nothing. The calling script prints its own
  # "[TEST] would iMessage ..." line; this only decides what result that
  # simulated send reports back.
  local result="${YMIR_NOTIFY_TEST_RESULT:-delivered}"
  case "$result" in
    delivered|failed|hung) : ;;
    *) result="delivered" ;;
  esac
  printf '%s\n' "$result"
  [ "$result" = "delivered" ]
}
