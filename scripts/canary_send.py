#!/usr/bin/env python3
"""Send one delivery canary from the Studio and record what actually happened.

Layer 1, sending half. Runs as com.adept.ymir.canary under launchd on the Mac
Studio every 2 hours. The verifying half is scripts/canary_verify.py, which
runs on the MacBook and reads the MacBook's own chat.db.

This half can only report that Messages accepted the text. "Accepted" is
exactly the claim that was false 205 times between 2026-07-15 and 2026-08-04:
the shell alerters called osascript, discarded its exit status, and logged
"alert sent" every single run while chat.db recorded zero of those messages.
So nothing in this file ever says "delivered". Delivery is proven on the other
machine by canary_verify.py or it is not proven at all.

THE MARKER CONTRACT, which the verifier enforces and nothing else in this tree
may break:

    YMIR-CANARY <unix epoch> i=<launchd interval in seconds>

One ASCII space between each part, and that string is the WHOLE message. The
verifier counts a canary only when the marker is the entire body, when the
epoch is close to the time the receiving device recorded the row, and when the
row arrived in the owner's own chat. Those rules exist because its alerts go to
the same chat it reads and because Ymir answers questions in that chat: a
marker quoted back into it would otherwise read as evidence and turn the check
green forever off the back of one real failure.

Two consequences for this file, and neither is optional.

  * A run that cannot compose a body matching that contract exactly refuses to
    send. Adding a prefix, a suffix, a second sentence or an out of range
    cadence would produce a message the verifier discards, and this side would
    log a clean send while the other side reported that nothing ever arrived.
  * Nothing here writes the literal marker into a file. data/canary_state.json
    and data/canary.log are the two most quotable artefacts in this system, and
    the failure scenario is ordinary: he asks Ymir why the canary is failing,
    or an agent quotes the state file in a report, and a complete valid canary
    lands in the evidence chat.db is supposed to provide. The state file keeps
    the epoch and the interval as their own fields, which is the same
    information without the shape.

What this half does guarantee on its own:

  * The attempt lands in data/canary_state.json BEFORE the send starts, with
    result "pending". If the machine panics or launchd kills the job mid send,
    the state file reads "pending" forever instead of keeping a stale "ok".
  * A wedged send is a first class outcome. On 2026-08-04 Messages reached a
    state where service enumeration blocked forever and a `get name` on the
    same app still answered instantly. SIGALRM bounds the whole run, the
    outcome is recorded as "hung", and the process exits non-zero so launchd's
    "last exit code" carries the failure off this box.
  * It never raises. Every path ends in a recorded result and a chosen exit
    code, so a traceback can never be mistaken for a healthy run.

Exit codes, all readable via `launchctl print gui/$(id -u)/com.adept.ymir.canary`:

  0  ok        Messages took the text
  2  config    no send target, ymir is not importable from this checkout, or
               the composed body does not match the marker contract above and
               would be discarded by the verifier
  3  failed    Messages refused the send
  4  hung      nothing came back inside the deadline
  5  error     unexpected exception, detail is in the state file and the log

Environment:
  YMIR_CANARY_TARGET      override the recipient
  YMIR_CANARY_INTERVAL_S  how often launchd runs this job (default 7200). It is
                          set in the plist right next to StartInterval and it
                          travels in the message body as "i=<seconds>", so the
                          verifier sizes its freshness window from the real
                          cadence instead of keeping a second copy of the
                          number that can drift out of step with this one. Over
                          MAX_INTERVAL_S the verifier discards the token, so
                          this file refuses to send rather than state a cadence
                          that quietly does nothing.
  YMIR_CANARY_DEADLINE_S  hard bound on one whole run (default 75)
"""
import json
import os
import re
import signal
import socket
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
STATE = os.path.join(DATA, "canary_state.json")

# Where a page goes when config.json carries no usable chat identifier.
#
# This was the owner's phone number, written into the source: personal data in a
# repository meant to become public, and a silent fallback that would page a
# baked-in number from a machine whose config was never filled in. It is an
# environment variable now, and an absent recipient makes the send UNDELIVERABLE
# and reported, never assumed.
DEFAULT_TARGET = os.environ.get("YMIR_ALERT_TARGET", "").strip()
# The rule canary_verify.py applies on the other machine, kept here as a guard
# and not as a second source of truth. The verifier owns it; this copy only
# stops this file from sending something the verifier would ignore, which would
# read on that side as "no canary has ever landed" while this side logs "ok".
#
# Anchored, with literal single spaces, because that is what the verifier now
# requires: the marker has to be the whole message and the space between the
# parts has to be one ASCII space. \s+ on that side used to span newlines, so
# quoted prose read as a canary.
MARKER_CONTRACT_RE = re.compile(r"\AYMIR-CANARY \d{9,12}( i=\d{1,7})?\Z")
# The largest cadence the verifier will size its window from. Stating more than
# this gets the token discarded on that side, which silently drops the window
# back to its no-cadence fallback, so this side refuses instead.
MAX_INTERVAL_S = 86400
# The largest body this may send, and it is not a style rule.
#
# Most rows in the receiving chat.db carry the body only inside the
# attributedBody typedstream, and that is where the verifier has to read it. A
# body under 128 bytes sits directly behind one byte holding its length
# (measured on the MacBook 2026-08-05 across 400 messages), so a body under 32
# bytes sits behind a byte under 0x20, which is a control byte the verifier
# treats as framing. At 32 bytes and up the length byte becomes a space or a
# printable character, it joins the message text as far as any reader can tell,
# and the verifier's "the marker is the whole message" rule stops matching. It
# would then report that no canary has ever landed while this side logged clean
# sends, which is the founding failure with the machines swapped. The cadence
# bound above keeps the real body at 30 bytes or fewer; this is the check that
# says so out loud if that ever changes.
MAX_BODY_B = 31
INTERVAL_S = int(os.environ.get("YMIR_CANARY_INTERVAL_S", "7200"))
# 75s covers send_text's own 30s osascript bound with room for a slow import
# and a retry inside Messages. It is deliberately shorter than any sane
# StartInterval so two canaries can never overlap.
DEADLINE_S = int(os.environ.get("YMIR_CANARY_DEADLINE_S", "75"))
RECENT_KEEP = 12

STATE_FORMAT = "ymir-canary-v1"

NEEDLE = "YMIR-CANARY"
# A space where the real marker has a hyphen. canary_verify.py spells its own
# scrub the same way and for the same reason: neither of its patterns can match
# it, so a copy of this string can never be read back as a delivery.
SAFE_MARKER = "YMIR CANARY"

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_FAILED = 3
EXIT_HUNG = 4
EXIT_ERROR = 5

_EXIT_FOR = {
    "ok": EXIT_OK,
    "config": EXIT_CONFIG,
    "failed": EXIT_FAILED,
    "hung": EXIT_HUNG,
    "error": EXIT_ERROR,
}

# Filled in by main() before the send starts, read by the signal handlers.
_RUN = {}
_SETTLED = False


def redacted(body):
    """The marker with its hyphen removed, for anything that lands on disk.

    data/canary_state.json and data/canary.log are read by people and quoted by
    agents, and both of them end up in the chat that carries the canary. A
    complete marker sitting in either one is a canary somebody can paste into
    the evidence by accident. The epoch and the interval are separate fields in
    the state file, so nothing is lost by writing the shape out of the string.
    """
    return (body or "").replace(NEEDLE, SAFE_MARKER)


def _say(line):
    # Never let logging break the send path or the exit code.
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _load_state():
    try:
        with open(STATE) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except Exception:
        return {}


def _write_state(payload):
    # Atomic temp+replace, the same discipline every other state file in this
    # tree uses. A half written state file is a lie the watchdog would read.
    try:
        os.makedirs(DATA, exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        os.replace(tmp, STATE)
        return True
    except Exception as e:
        _say("  state write FAILED  %s: %s" % (type(e).__name__, e))
        return False


def _record(result, detail=""):
    """Write the finished record. Safe to call from a signal handler."""
    global _SETTLED
    if _SETTLED:
        return
    _SETTLED = True
    prior = _RUN.get("prior", {})
    now = time.time()
    started = _RUN.get("started_at", now)
    recent = prior.get("recent")
    if not isinstance(recent, list):
        recent = []
    entry = {
        "epoch": _RUN.get("epoch"),
        "result": result,
        "elapsed_s": round(now - started, 2),
    }
    ok = (result == "ok")
    bad_run = 0 if ok else int(prior.get("consecutive_bad") or 0) + 1
    payload = {
        "format": STATE_FORMAT,
        "host": _RUN.get("host", ""),
        "target": _RUN.get("target", ""),
        "interval_s": INTERVAL_S,
        "deadline_s": DEADLINE_S,
        "marker_redacted": redacted(_RUN.get("marker", "")),
        "epoch": _RUN.get("epoch"),
        "started_at": started,
        "finished_at": now,
        "elapsed_s": entry["elapsed_s"],
        "result": result,
        "detail": detail,
        "last_ok_epoch": _RUN.get("epoch") if ok else prior.get("last_ok_epoch"),
        "consecutive_bad": bad_run,
        "recent": ([entry] + recent)[:RECENT_KEEP],
    }
    _write_state(payload)


def _on_deadline(signum, frame):
    # The wedge case. Do not unwind through subprocess cleanup, which is the
    # code most likely to block when Messages is the thing that is stuck.
    # Record, then leave immediately with a code launchd will show.
    _record("hung", "no answer from the send path within %ds. Messages is "
                    "wedged, so nothing was delivered." % DEADLINE_S)
    _say("  result         hung  (deadline %ds)" % DEADLINE_S)
    os._exit(EXIT_HUNG)


def _on_term(signum, frame):
    _record("hung", "killed by signal %d mid send. Delivery unproven." % signum)
    _say("  result         hung  (signal %d)" % signum)
    os._exit(EXIT_HUNG)


def _target():
    env = (os.environ.get("YMIR_CANARY_TARGET") or "").strip()
    if env:
        return env
    # Read config rather than hardcoding. healthcheck.sh reads the web port
    # from config for the same reason: a hardcoded copy drifted before.
    try:
        with open(os.path.join(ROOT, "config.json")) as f:
            got = json.load(f)
        chat = ((got.get("imessage") or {}).get("chat_identifier") or "").strip()
    except Exception:
        chat = ""
    if chat and not chat.startswith("PUT-"):
        return chat
    return DEFAULT_TARGET


def _send(target, body):
    """Return (result, detail). Never raises."""
    sys.path.insert(0, ROOT)
    try:
        from ymir.transports import imessage as im
    except Exception as e:
        return "config", "cannot import ymir.transports.imessage from %s: %s: %s" % (
            ROOT, type(e).__name__, e)

    # send_text_result reports ok / failed / hung separately. send_text is the
    # older bool front door. Accept either so this canary keeps working across
    # a deploy that has only one of them.
    fn = getattr(im, "send_text_result", None)
    try:
        if fn is not None:
            res = fn(target, body)
            status = getattr(res, "status", "")
            if status in ("ok", "failed", "hung"):
                return status, str(getattr(res, "detail", "") or "")
            return "error", "send_text_result returned an unknown status %r" % (status,)
        got = im.send_text(target, body)
        if got:
            return "ok", ""
        return "failed", "send_text returned False"
    except Exception as e:
        # An older send_text raised subprocess.TimeoutExpired on a wedge. Read
        # that as hung rather than as a generic crash, because the two want
        # different responses from whoever sees the alert.
        if type(e).__name__ == "TimeoutExpired":
            return "hung", "send raised TimeoutExpired: %s" % e
        return "error", "%s: %s" % (type(e).__name__, e)


def marker_body(epoch, interval_s):
    """The one place the canary text is composed.

    The "i=" token carries this job's real launchd cadence over the very
    channel being tested, so the two halves cannot disagree about how stale is
    too stale. It is a function rather than an inline format string so a test
    can hand the exact bytes this sends to the verifier's own matcher and prove
    the contract still holds across both files.
    """
    return "YMIR-CANARY %d i=%d" % (int(epoch), int(interval_s))


def main():
    epoch = int(time.time())
    body = marker_body(epoch, INTERVAL_S)
    target = _target()

    _RUN.update({
        "prior": _load_state(),
        "started_at": time.time(),
        "epoch": epoch,
        "marker": body,
        "target": target,
        "host": socket.gethostname(),
    })

    _say("=== ymir canary %s ===" % time.strftime("%F %T"))
    _say("  target         %s" % target)
    # The hyphen is dropped on purpose. This log is quoted into the chat that
    # carries the canary, and a full marker there is a canary the verifier could
    # read back as a delivery. What went on the wire has the hyphen.
    _say("  marker         %s  (hyphen removed for this log only)" % redacted(body))

    if (not MARKER_CONTRACT_RE.search(body) or INTERVAL_S > MAX_INTERVAL_S
            or len(body.encode("utf-8")) > MAX_BODY_B):
        # A message the verifier will not recognise is worse than no message:
        # this side would log a clean send while the other side reported that
        # nothing has ever arrived. Refuse instead. The exit code is a config
        # fault, which launchd carries off this box.
        detail = ("the composed body %r (%d bytes) is not exactly the marker "
                  "contract: one ASCII space between parts, a 9 to 12 digit "
                  "epoch, an optional cadence of at most %ds, at most %d bytes "
                  "in total, and nothing else in the message. "
                  "canary_verify.py would not count it as a canary, so nothing "
                  "was sent."
                  % (redacted(body), len(body.encode("utf-8")), MAX_INTERVAL_S,
                     MAX_BODY_B))
        _record("config", detail)
        _say("  result         config  %s" % detail)
        return EXIT_CONFIG

    # Written BEFORE the attempt. A run that dies without finishing leaves
    # "pending" behind, which reads as an honest unknown. Writing the outcome
    # first is exactly the bug that let 205 undelivered pages look delivered.
    _write_state({
        "format": STATE_FORMAT,
        "host": _RUN["host"],
        "target": target,
        "interval_s": INTERVAL_S,
        "deadline_s": DEADLINE_S,
        "marker_redacted": redacted(body),
        "epoch": epoch,
        "started_at": _RUN["started_at"],
        "finished_at": None,
        "elapsed_s": None,
        "result": "pending",
        "detail": "send in flight",
        "last_ok_epoch": _RUN["prior"].get("last_ok_epoch"),
        "consecutive_bad": _RUN["prior"].get("consecutive_bad") or 0,
        "recent": _RUN["prior"].get("recent") or [],
    })

    signal.signal(signal.SIGALRM, _on_deadline)
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    signal.alarm(DEADLINE_S)

    result, detail = _send(target, body)

    signal.alarm(0)
    _record(result, detail)

    elapsed = time.time() - _RUN["started_at"]
    _say("  result         %s  (%.1fs)" % (result, elapsed))
    if detail:
        _say("  detail         %s" % detail)
    if result == "ok":
        # Deliberately not the word "delivered". Messages took the text and
        # that is the whole of what this machine can honestly claim.
        _say("  note           handed to Messages. Delivery is proven by "
             "canary_verify.py on the MacBook, never here.")
    else:
        _say("  note           nothing was handed to Messages on this run.")
    return _EXIT_FOR.get(result, EXIT_ERROR)


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:  # last resort, still a recorded outcome
        _record("error", "%s: %s" % (type(e).__name__, e))
        _say("  result         error  %s: %s" % (type(e).__name__, e))
        code = EXIT_ERROR
    sys.exit(code)
