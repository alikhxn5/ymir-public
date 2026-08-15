#!/bin/bash
# watchdog.sh — external liveness monitor for Ymir (launchd, every 5 min).
#
# Why external: Ymir can die in ways it can't self-report. The classic one is
# Full Disk Access silently breaking after `brew upgrade python` swaps the
# interpreter — launchd happily relaunches the daemon, but it can no longer
# read chat.db and the iMessage poll loop wedges. Three trouble signals:
#
#   1. heartbeat  — .heartbeat mtime older than HEARTBEAT_STALE_S (loop hung/dead)
#   2. web        — local web app (port from config.json) not answering
#   3. FDA canary — chat.db not readable via a read-only sqlite3 query;
#                   a restart can't fix a revoked TCC grant, so this is
#                   alert-only with re-grant instructions
#
# Self-heal: launchd KeepAlive only covers a process that EXITS; a hung loop
# stays down forever. On heartbeat/web trouble we `launchctl kickstart -k`
# the job (bootstrapping it from ~/Library/LaunchAgents if it was unloaded)
# and re-probe. We only iMessage the user when the restart did NOT help.
#
# Debounce: while something is down we alert at most once per ALERT_EVERY_S
# (~30 min) via a stamp file in data/. The stamp is written ONLY after a
# confirmed delivery, so a page that never reached him cannot buy 30 minutes
# of silence. On recovery the stamp is cleared AND a one-shot "all clear" note
# is sent so an outage never ends in ambiguity.
#
# Stamp format: "<epoch> delivered". healthcheck.sh reads that second field to
# decide whether the watchdog really reached him before it suppresses its own
# page, and THIS script reads it too before letting a stamp debounce anything.
# A bare epoch is an old-format stamp, written for a page that was never
# confirmed, so it proves nothing and buys no silence. The live Studio has such
# stamps on disk right now, so this is the deploy-day behaviour, not a
# hypothetical.
#
# Dead-man's switch (who watches whom): this watchdog watches the DAEMON
# (heartbeat/web/FDA + launchd job loaded). The daemon's selfmonitor plugin
# watches THIS watchdog back, by checking the liveness stamp below plus
# `launchctl print` of our label. Every run, healthy or not, writes the
# current epoch to data/.watchdog-liveness and logs one line, so log silence
# is no longer indistinguishable from death. That stamp is written once the
# health evaluation is complete and BEFORE any send is attempted: a send can
# now hang for the full notify timeout, and a watchdog stuck warning him must
# not read as a watchdog that died.
#
# Test mode: YMIR_WATCHDOG_TEST=1 echoes instead of restarting or messaging,
# and skips launchctl probes entirely. YMIR_NOTIFY_TEST_RESULT drives what the
# simulated send reports back (delivered, failed or hung). Test mode also moves
# the debounce stamp aside (see STAMP below), because a mode documented as
# "echo instead of send" must not be able to silence real paging.
set -u

# The shared sender. Sourced from this script's own directory, never from
# YMIR_DIR, because the tests point YMIR_DIR at a throwaway tree.
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/notify.sh"

# Default repo root = the checkout this script lives in (scripts/..), so the
# watchdog follows the repo wherever it sits. YMIR_DIR still wins, which is how
# the unit tests point it at a throwaway tree.
YMIR_DIR="${YMIR_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LABEL="com.adept.ymir"
HEARTBEAT="${YMIR_DIR}/.heartbeat"
CONFIG="${YMIR_DIR}/config.json"
CHAT_DB="${HOME}/Library/Messages/chat.db"
HEARTBEAT_STALE_S="${YMIR_HEARTBEAT_STALE_S:-180}"
ALERT_EVERY_S="${YMIR_ALERT_EVERY_S:-1800}"    # ~30 min between alerts while down
STAMP="${YMIR_DIR}/data/.watchdog-alert"       # last-alert timestamp stamp file
LIVENESS="${YMIR_DIR}/data/.watchdog-liveness" # positive proof-of-run stamp
TEST_MODE="${YMIR_WATCHDOG_TEST:-0}"
UID_NUM="$(id -u)"
now="$(date +%s)"

# Test mode gets its own debounce stamp. Running the documented test mode used
# to write the LIVE stamp, so one `YMIR_WATCHDOG_TEST=1 bash watchdog.sh` on the
# Studio bought the full ALERT_EVERY_S of real silence for a page that was only
# ever echoed to a terminal. The stamp is still written, read and cleared here
# exactly as it is in production, under a name production never reads, so the
# discipline stays covered by tests while the live file stays untouched.
[ "$TEST_MODE" = "1" ] && STAMP="${STAMP}.test"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1"
}

stamp_liveness() {
  # The positive liveness signal the daemon's selfmonitor watches. Written
  # once the health evaluation is complete, so it means "completed a full
  # evaluation", not "started". It is written BEFORE any alert is attempted:
  # a send can hang for the whole notify timeout, and a watchdog that is stuck
  # warning him must not look dead to the thing watching it.
  mkdir -p "${YMIR_DIR}/data" 2>/dev/null || true
  printf '%s\n' "$(date +%s)" > "$LIVENESS" 2>/dev/null || true
}

# --------------------------------------------------------------------------- #
# Config access (port + alert target live in config.json)
# --------------------------------------------------------------------------- #

PY="${YMIR_DIR}/.venv/bin/python"
[ -x "$PY" ] || PY="/usr/bin/python3"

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
    pass' "$CONFIG" "$@" 2>/dev/null
}

PORT="$(cfg web port)"
[ -n "$PORT" ] || PORT=8787
# The HOST matters as much as the port. `web.host` is the bind address, and on
# a laptop it is deliberately the machine's Tailscale address so the UI is
# reachable from the phone but not from cafe wifi. Probing a hardcoded
# 127.0.0.1 against that bind fails on a perfectly healthy daemon, and this
# script's response to a failed probe is to kickstart the service and then text
# the owner: a hardcoded loopback here is a restart loop every StartInterval
# plus an alert every ALERT_EVERY_S, against a service that was fine.
# 0.0.0.0 is a bind wildcard, not a destination, so it maps back to loopback.
WEB_HOST="$(cfg web host)"
case "$WEB_HOST" in ""|"0.0.0.0"|"::") WEB_HOST=127.0.0.1 ;; esac
CHAT_ID="$(cfg imessage chat_identifier)"

WEB_ENABLED=0
case "$(cfg web enabled)" in True|true|1) WEB_ENABLED=1 ;; esac
IMSG_ENABLED=0
case "$(cfg imessage enabled)" in True|true|1) IMSG_ENABLED=1 ;; esac

# --------------------------------------------------------------------------- #
# Log rotation — ymir.log rotates itself; launchd.log and watchdog.log don't.
# Snapshot to .1 then truncate in place so launchd's open fd keeps the inode.
# --------------------------------------------------------------------------- #

MAX_LOG_BYTES="${YMIR_LOG_MAX_BYTES:-5242880}"   # 5 MiB
for logfile in "${YMIR_DIR}/data/launchd.log" "${YMIR_DIR}/data/watchdog.log" "${YMIR_DIR}/data/healthcheck.log"; do
  [ -f "$logfile" ] || continue
  size="$(stat -f%z "$logfile" 2>/dev/null || echo 0)"
  if [ "$size" -gt "$MAX_LOG_BYTES" ]; then
    cp -f "$logfile" "${logfile}.1" 2>/dev/null || continue
    : > "$logfile"
    log "rotated ${logfile} (${size} bytes) -> ${logfile}.1"
  fi
done

# --------------------------------------------------------------------------- #
# Probes
# --------------------------------------------------------------------------- #

heartbeat_age() {
  # Echo seconds since heartbeat mtime, or "missing".
  if [ ! -f "$HEARTBEAT" ]; then
    echo missing
    return
  fi
  mtime="$(stat -f%m "$HEARTBEAT" 2>/dev/null)" || { echo missing; return; }
  echo $(( $(date +%s) - mtime ))
}

web_ok() {
  curl -s -o /dev/null -m 5 "http://${WEB_HOST}:${PORT}/"
}

chat_db_ok() {
  # Full Disk Access canary: a read-only query against Messages' chat.db,
  # run with the SAME venv python binary the daemon uses. /usr/bin/sqlite3
  # has no FDA grant of its own under launchd (chronic false alarm), while
  # the venv python is exactly the TCC client that must keep its grant, so
  # this fails precisely when the daemon itself would (e.g. brew upgrade
  # swapping the Cellar binary).
  "${YMIR_DIR}/.venv/bin/python" - "$CHAT_DB" <<'PY' >/dev/null 2>&1
import sqlite3, sys
con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
con.execute("SELECT count(*) FROM sqlite_master")
con.close()
PY
}

# --------------------------------------------------------------------------- #
# Self-heal
# --------------------------------------------------------------------------- #

kickstart_ymir() {
  # Force-restart the LaunchAgent; if it isn't loaded at all (e.g. after a
  # manual bootout), bootstrap it from the plist. Never restarts in test mode.
  if [ "$TEST_MODE" = "1" ]; then
    log "[TEST] would kickstart ${LABEL}"
    return 1
  fi
  if /bin/launchctl kickstart -k "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
    return 0
  fi
  /bin/launchctl bootstrap "gui/${UID_NUM}" \
    "${HOME}/Library/LaunchAgents/${LABEL}.plist" >/dev/null 2>&1
}

heal_ymir() {
  # Restart Ymir and wait up to ~2 min for a FRESH heartbeat.
  kickstart_ymir || return 1
  i=0
  while [ "$i" -lt 24 ]; do
    sleep 5
    age=$(( $(date +%s) - $(stat -f%m "$HEARTBEAT" 2>/dev/null || echo 0) ))
    [ "$age" -le 30 ] && return 0
    i=$(( i + 1 ))
  done
  return 1
}

job_loaded() {
  # Read-only launchd introspection: is the job with this label loaded?
  /bin/launchctl print "gui/${UID_NUM}/$1" >/dev/null 2>&1
}

monitor_registered() {
  # Since the LAST "ymir starting" line, did selfmonitor register its
  # self_check job? A monitoring plugin whose startup() failed is silently
  # absent — the daemon looks healthy while running unmonitored.
  awk '/ymir starting/{seen=0} /self_check registered/{seen=1} END{exit seen?0:1}' \
    "${YMIR_DIR}/data/ymir.log" 2>/dev/null
}

boot_age() {
  # Seconds since the last "ymir starting" log line, or fail if unknowable
  # (no line in the current — possibly rotated — log file).
  line="$(grep 'ymir starting' "${YMIR_DIR}/data/ymir.log" 2>/dev/null | tail -1)"
  [ -n "$line" ] || return 1
  ts="$(printf '%s\n' "$line" | awk '{print $1" "$2}' | cut -d, -f1)"
  b="$(date -j -f '%Y-%m-%d %H:%M:%S' "$ts" +%s 2>/dev/null)" || return 1
  echo $(( now - b ))
}

# --------------------------------------------------------------------------- #
# Evaluate health -> self-heal -> collect problems (empty == healthy)
# --------------------------------------------------------------------------- #

problems=()

hb="$(heartbeat_age)"
hb_bad=0
if [ "$hb" = "missing" ]; then
  hb_bad=1; hb_desc="heartbeat file missing"
elif [ "$hb" -gt "$HEARTBEAT_STALE_S" ]; then
  hb_bad=1; hb_desc="no heartbeat for ${hb}s"
fi

web_bad=0
if [ "$WEB_ENABLED" = "1" ] && ! web_ok; then
  web_bad=1
fi

# Daemon job actually loaded in launchd? A fresh heartbeat with an UNLOADED
# job means an orphaned process launchd will never supervise again.
job_bad=0
if [ "$TEST_MODE" != "1" ] && ! job_loaded "$LABEL"; then
  job_bad=1
fi

if [ "$hb_bad" = "1" ] || [ "$web_bad" = "1" ] || [ "$job_bad" = "1" ]; then
  if [ "$hb_bad" = "1" ]; then
    : # hb_desc already set
  elif [ "$job_bad" = "1" ]; then
    hb_desc="launchd job ${LABEL} not loaded"
  else
    hb_desc="web app on :${PORT} not answering"
  fi
  if heal_ymir; then
    log "self-healed: ymir restarted (${hb_desc})"
    # Heartbeat is fresh; give the web server a beat and re-probe it too.
    if [ "$WEB_ENABLED" = "1" ] && ! web_ok; then
      sleep 5
      if ! web_ok; then
        problems+=("Web app on :${PORT} still not answering after a restart (check ${YMIR_DIR}/data/launchd.log).")
      fi
    fi
    if [ "$job_bad" = "1" ] && ! job_loaded "$LABEL"; then
      problems+=("launchd job ${LABEL} is not loaded and bootstrap didn't take. Ymir is running unsupervised or not at all (launchctl bootstrap gui/${UID_NUM} ~/Library/LaunchAgents/${LABEL}.plist).")
    fi
  else
    problems+=("Ymir stopped responding (${hb_desc}) and auto-restart didn't fix it (launchctl kickstart ${LABEL}).")
  fi
fi

# FDA canary — restart-proof failure, so no kickstart: alert with instructions.
if [ "$IMSG_ENABLED" = "1" ] && ! chat_db_ok; then
  problems+=("Full Disk Access canary failed: cannot read ${CHAT_DB}. If you ran 'brew upgrade python', re-grant Full Disk Access to ${YMIR_DIR}/.venv/bin/python (System Settings > Privacy & Security > Full Disk Access). Restarting won't fix this.")
fi

# Monitoring-absent canary: the daemon is up, but did selfmonitor actually
# register its self_check job after the last boot? A plugin whose startup()
# failed is silently missing — including the one that watches everything else.
# Grace: only judged once the boot is >10 min old and only if enabled.
if [ "$hb_bad" = "0" ]; then
  case "$(cfg selfmonitor enabled)" in
    False|false|0) : ;;  # explicitly disabled — absence is intentional
    *)
      if age_since_boot="$(boot_age)" && [ "$age_since_boot" -ge 600 ]; then
        if ! monitor_registered; then
          problems+=("Ymir is running but selfmonitor never registered its self_check job after the last boot, so the daemon is UNMONITORED (grep 'startup failed' ${YMIR_DIR}/data/ymir.log).")
        fi
      fi
      ;;
  esac
fi

# --------------------------------------------------------------------------- #
# Alerting with debounce
# --------------------------------------------------------------------------- #

# Every run stamps liveness here: the evaluation above is finished, and the
# sends below can block for the full notify timeout.
stamp_liveness

ALERT_RESULT=""

send_alert() {
  # Attempt one alert. Sets ALERT_RESULT to delivered / failed / hung /
  # unconfigured and returns 0 ONLY on a confirmed delivery. Nothing here may
  # be assumed: the caller decides what to stamp and what to log from the
  # result, and no caller writes a debounce stamp on anything but delivered.
  body="$1"
  if [ "$TEST_MODE" = "1" ]; then
    log "[TEST] would iMessage ${CHAT_ID:-<unset>}: ${body}"
    ALERT_RESULT="$(ymir_notify_simulate)"
    [ "$ALERT_RESULT" = "delivered" ]
    return
  fi
  case "$CHAT_ID" in
    ""|PUT-*)
      log "no imessage.chat_identifier configured; alert NOT sent: ${body}"
      ALERT_RESULT="unconfigured"
      return 1
      ;;
  esac
  ALERT_RESULT="$(ymir_notify_send "$YMIR_DIR" "$CHAT_ID" "$body")"
  rc=$?
  [ -n "$ALERT_RESULT" ] || ALERT_RESULT="unknown"
  [ "$rc" -eq 0 ] && [ "$ALERT_RESULT" = "delivered" ]
}

if [ "${#problems[@]}" -eq 0 ]; then
  # Healthy. The old script exited here in TOTAL SILENCE — log silence was
  # indistinguishable from the watchdog being dead. Now every healthy run
  # logs one compact line and refreshes the liveness stamp.
  log "ok hb=${hb}s web=$([ "$WEB_ENABLED" = "1" ] && echo on || echo off) imsg=$([ "$IMSG_ENABLED" = "1" ] && echo on || echo off)"
  if [ -f "$STAMP" ]; then
    if ymir_stamp_says_delivered "$STAMP"; then
      # We alerted during the outage that just ended, so close the loop once.
      # The stamp is the record of that outage, so it is cleared only once the
      # all clear is confirmed delivered. A failed all clear retries next run.
      if send_alert "✅ Ymir watchdog: all clear, the earlier problem has recovered."; then
        log "recovery notice delivered"
        rm -f "$STAMP" 2>/dev/null || true
      else
        log "recovery notice FAILED to send (${ALERT_RESULT}), will retry next run"
      fi
    else
      # Old-format stamp with no proof of delivery. He was never told about the
      # outage it records, so there is no outage to close out and an all clear
      # would be the first he heard of either half. Drop it, so it also cannot
      # debounce the next real page.
      rm -f "$STAMP" 2>/dev/null || true
      log "cleared a debounce stamp that recorded no delivery; no all clear sent, because he was never paged about it"
    fi
  fi
  exit 0
fi

msg="⚠️ Ymir watchdog:"
for p in "${problems[@]}"; do
  msg="${msg}
- ${p}"
done

last=0
if ymir_stamp_says_delivered "$STAMP"; then
  # Field 1 is the epoch. Only a stamp whose field 2 says "delivered" is
  # allowed to hold the window open.
  last="$(head -1 "$STAMP" 2>/dev/null | cut -d' ' -f1 | tr -d '[:space:]')"
  case "$last" in ''|*[!0-9]*) last=0 ;; esac   # guard against a garbled stamp
elif [ -f "$STAMP" ]; then
  # Old format, or garbage. It records an attempt at best, and an attempt is
  # not a page he received, so it buys no silence.
  log "ignoring a debounce stamp that records no delivery; paging anyway"
fi

if [ $(( now - last )) -ge "$ALERT_EVERY_S" ]; then
  if send_alert "$msg"; then
    # Stamp only now. The debounce window starts when he was actually told,
    # never when we merely tried.
    mkdir -p "${YMIR_DIR}/data"
    printf '%s delivered\n' "$now" > "$STAMP" 2>/dev/null || true
    log "alert delivered: ${msg}"
  else
    # No stamp, so the next run retries in ~5 min instead of going quiet for
    # the full debounce window on a page he never saw.
    log "alert FAILED to send (${ALERT_RESULT}), will retry next run: ${msg}"
  fi
else
  log "trouble but debounced ($(( now - last ))s since last alert): ${msg}"
fi

exit 0
