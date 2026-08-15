"""Guest-chat health for Ymir. Prints a human report to stdout plus a few
machine lines that guest_health.sh consumes and strips from the report. Kept
out of the shell so there is no bash-3.2 heredoc fragility. Never loads a
/g/<token> page (that would bind it).

argv:
  <root> [--notify]                    run the checks and report
  <root> --record-delivery <alert|recovery>
                                       write or clear the debounce stamp after
                                       the shell has CONFIRMED a delivery

Machine lines, always last, always consumed by the shell:
  HEALTH::<n>          number of guest issues found; 0 means healthy. This is
                       what the job's exit status is built from. Its absence
                       means the verdict is unknown, which is never a pass.
  ALERT::<message>     send this. Only after a confirmed delivery does the
                       shell call back with --record-delivery alert, which
                       starts the debounce window.
  RECOVERY::<message>  same, with --record-delivery recovery, which clears it.

This file used to write the stamp at the moment it emitted ALERT::, before the
shell had even attempted the send. Every undelivered page therefore bought six
hours of silence and left a stamp claiming he had been told. The stamp is now
written only by --record-delivery, which only runs on a confirmed delivery, and
it is only READ as a debounce when it says "delivered". Stamp format is
"<epoch> delivered", matching watchdog.sh and healthcheck.sh.

Env:
  YMIR_GUEST_ALERT_EVERY_S  debounce window in seconds (default 21600)
  YMIR_GUEST_TEST=1         the shell's test mode. Moves the stamp aside so a
                            mode documented as "print the alert instead of
                            sending it" cannot silence real guest alerting.
"""
import json
import os
import re
import sys
import time
import urllib.request

root = sys.argv[1]
args = sys.argv[2:]
notify = "--notify" in args
STAMP = os.path.join(root, "data", ".guest_health.alert")
# Test mode writes and reads its own stamp. YMIR_GUEST_TEST=1 is documented as
# "print the alert instead of sending it", and it used to call back into
# --record-delivery against the LIVE stamp, so one documented test run on the
# Studio bought the full window of real silence with nothing sent. The shell
# passes this same variable through on both calls, so the report half and the
# --record-delivery half always agree on which file they mean.
if os.environ.get("YMIR_GUEST_TEST") == "1":
    STAMP += ".test"
ALERT_EVERY_S = int(os.environ.get("YMIR_GUEST_ALERT_EVERY_S", "21600"))


def stamp_delivered_epoch():
    """Epoch of the last CONFIRMED delivery, or 0.0 when there is none.

    Field 1 is the epoch, field 2 is the word that makes the record a delivery
    rather than an attempt. A legacy bare-epoch stamp proves nothing, so it
    reads as 0.0 and buys no silence. Live on the Studio right now:
    .guest_health.alert is exactly such a stamp, written for a page that was
    never delivered, while Wilma has been locked out all day. Unknown is
    never treated as a pass, so the next run pages instead of staying quiet.
    """
    try:
        with open(STAMP) as fh:
            fields = fh.read().split()
    except Exception:
        return 0.0
    if len(fields) < 2 or fields[1] != "delivered":
        return 0.0
    try:
        return float(fields[0])
    except ValueError:
        return 0.0


def record_delivery(kind):
    """Called by guest_health.sh only after a send is confirmed delivered."""
    if kind == "alert":
        os.makedirs(os.path.dirname(STAMP), exist_ok=True)
        # "<epoch> delivered" matches the watchdog and healthcheck stamps: the
        # second field is what makes the record a delivery and not an attempt.
        with open(STAMP, "w") as fh:
            fh.write("%s delivered\n" % time.time())
    elif kind == "recovery":
        try:
            os.remove(STAMP)
        except FileNotFoundError:
            pass
    else:
        sys.stderr.write("unknown delivery kind: %r\n" % (kind,))
        raise SystemExit(2)


if "--record-delivery" in args:
    i = args.index("--record-delivery")
    record_delivery(args[i + 1] if len(args) > i + 1 else "")
    raise SystemExit(0)


def load(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


cfg = load(os.path.join(root, "config.json"), {})
guests = cfg.get("guests", {}) if isinstance(cfg, dict) else {}
people = [p for p in guests.get("people", []) if isinstance(p, dict)]
port = guests.get("port", 8788)

# 1. surface probe (non-binding health endpoint)
surface_ok = False
try:
    req = urllib.request.Request(
        "http://127.0.0.1:%s/gapi/ping" % port,
        headers={"Host": "chat.ilovemcars.com"})
    with urllib.request.urlopen(req, timeout=6) as r:
        surface_ok = (r.status == 200)
except Exception:
    surface_ok = False

devices = load(os.path.join(root, "data/guests/_devices.json"), {}).get("devices", {})
consent = load(os.path.join(root, "data/guests_consent.json"), {}).get("entries", [])
consented = {e.get("guest_id") for e in consent if isinstance(e, dict)}

# recent refusals per guest from a bounded tail of the daemon log
refus = {}
try:
    with open(os.path.join(root, "data/ymir.log"), "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400_000))
        tail = f.read().decode("utf-8", "replace")
    for m in re.finditer(r"GUEST LINK REFUSED.*?guest=(\w+)", tail):
        refus[m.group(1)] = refus.get(m.group(1), 0) + 1
except Exception:
    pass

ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,38}$")
problems = []
rows = []
for p in people:
    gid = p.get("id", "")
    name = p.get("name", gid)
    if not p.get("enabled", False):
        rows.append((name, "disabled", ""))
        continue
    tok = p.get("token", "")
    bad = []
    if not (isinstance(tok, str) and len(tok) >= 24 and re.fullmatch(r"[0-9a-fA-F]+", tok or "")):
        bad.append("bad-token")
    if not ID_RE.match(gid or ""):
        bad.append("bad-id")
    r = refus.get(gid, 0)
    # Locked out only if a binding still HOLDS and this consented person is
    # refused. A cleared or rotated binding rebinds on next open, not a lockout.
    locked = (gid in consented) and r > 0 and (gid in devices)
    if bad:
        problems.append(name + " [" + "+".join(bad) + "]")
        rows.append((name, "MISCONFIGURED", "+".join(bad)))
    elif locked:
        problems.append(name + " [locked-out x" + str(r) + "]")
        rows.append((name, "LOCKED OUT", "refused x" + str(r) + ", rotate token"))
    else:
        rows.append((name, "ok", "refusals=" + str(r)))

# report
print("=== guest health " + time.strftime("%F %T") + " ===")
print("  surface        " + ("ok" if surface_ok else "DOWN"))
for name, status, note in rows:
    print("  %-14s %-14s %s" % (name, status, note))

issues = (0 if surface_ok else 1) + len(problems)
print("  == " + ("all guest chats healthy" if issues == 0 else str(issues) + " guest issue(s)") + " ==")

# decide alert (with debounce), print final directive line
directive = "OK"
if issues > 0:
    parts = []
    if not surface_ok:
        parts.append("surface DOWN")
    if problems:
        parts.append(str(len(problems)) + " need attention: " + "; ".join(problems))
    msg = "Ymir guest chats: " + ". ".join(parts)
    now = time.time()
    last = stamp_delivered_epoch()
    if last == 0.0 and os.path.exists(STAMP):
        print("  (ignoring a debounce stamp that records no delivery)")
    if notify and (now - last) >= ALERT_EVERY_S:
        directive = "ALERT::" + msg
        # No stamp here. The shell writes it through --record-delivery once
        # the send is confirmed, so a page he never got does not silence the
        # next six hours of runs.
    else:
        print("  (alert debounced or notify off)")
else:
    if notify and stamp_delivered_epoch() > 0:
        directive = "RECOVERY::Ymir guest chats: all clear, every friend chat healthy again."
        # The stamp is cleared by --record-delivery recovery rather than here,
        # so a failed all clear is retried on the next run.
    elif notify and os.path.exists(STAMP):
        # A stamp that records no delivery. He was never paged about the outage
        # it claims, so an all clear would be the first he heard of either half.
        # Drop it instead, which also stops it lingering as a false record.
        try:
            os.remove(STAMP)
            print("  (cleared a stamp that recorded no delivery; no all clear "
                  "sent, because he was never paged about it)")
        except OSError:
            pass

print("HEALTH::%d" % issues)
print(directive)
