#!/usr/bin/env python3
r"""Prove the Studio's canary actually arrived, by reading this Mac's own chat.db.

Layer 1, verifying half. Runs as com.adept.ymir.canaryverify under launchd on
the MacBook. The sending half is scripts/canary_send.py on the Studio.

This is the one probe that would have caught the founding failure: between
2026-07-15 and 2026-08-04 the shell alerters logged 205 sends and chat.db held
zero of them. Every check in that period asked the sender whether it had sent.
This check asks the receiving device whether anything arrived, which is the
only question with an honest answer.

Five things it gets right that a naive version gets wrong.

1. It searches message.text AND the attributedBody blobs. On this MacBook
   44,639 rows carry a NULL text with a non-NULL attributedBody and 0 rows
   carry text with no blob, so a text-only search is not a partial check, it is
   a check that misses the majority of messages. Verified 2026-08-04 against a
   known live marker: 82 text hits, 140 blob hits, 58 of them blob only.

2. It decodes the blob in the encoding it actually matched, and it decodes with
   "replace" rather than "ignore". The body sits in the typedstream as plain
   UTF-8 today. A UTF-16LE spelling is also matched, and the bytes that matched
   it are then decoded as UTF-16LE. An earlier version matched the UTF-16LE
   needle and decoded the same bytes as UTF-8, which cannot ever yield the
   epoch, so every UTF-16 canary silently lost its cadence token. A later one
   decoded with "ignore", which deletes framing bytes and glues what sits on
   either side of them into one string: that turned b"no YMIR-CANARY" +
   b"\x86\x20" + b"1785900000" into a canary. Framing now decodes to U+FFFD,
   which is not a body character and ends a body run.

3. A canary is the WHOLE message, its epoch is separated from the marker by a
   single ASCII space, it arrived in the owner's own chat, and its epoch is not
   far behind the time this device recorded the row. Four independent rules,
   all of them for one reason. The alert this script sends goes to the chat
   this script reads, Ymir answers questions in that same chat, and
   data/canary_state.json used to hold the literal marker. So "why is the
   canary failing", answered by quoting that file or canary.log, would have
   put a complete valid canary into the evidence this check reads, cadence
   token and all, and this check would then have passed off Ymir's own reply
   while the Studio's send path was dead. A fifth rule lives in the sending
   half: scripts/canary_send.py no longer writes the literal marker into its
   state file or its log, so the most quotable copy of one is gone.

   What each rule refuses. All six inputs below come from a review that ran
   them against the shipped matcher and got a canary back:

     whole message  '{"marker": "YMIR-CANARY 1785900000 i=7200", ...}', the
                    same line inside a code fence in an agent report, and
                    "hey what does YMIR-CANARY 1785900000 mean"
     single space   "Ymir status: no YMIR-CANARY\n1785908322 rows scanned",
                    where \s+ spanned the newline and read a row count as the
                    epoch
     owner's chat   a canary shaped string in any other conversation, from
                    anyone
     epoch sanity   "YMIR-CANARY 000000000", and any marker copied out of a
                    file long after it was composed

   Limits, stated rather than implied. The whole-message rule is applied to
   message.text and to a UTF-8 attributedBody, where framing decodes to U+FFFD
   or to control bytes and cannot be mistaken for body text. It is NOT applied
   to the UTF-16LE spelling of a blob, whose framing decodes to ordinary
   letters; that path is accepted on the shape and the epoch alone. Every
   message sampled in the owner's chat on 2026-08-05 (400 of 400) carried a
   plain UTF-8 body inside the blob, so the UTF-16 path is a fallback that has
   never fired here.

   No filter on is_from_me. Measured on this Mac 2026-08-05: rows whose text
   holds "Ymir self-check", the daemon's own message to the same self-chat,
   split 58 with is_from_me 0 and 22 with is_from_me 1. Both directions carry
   real copies, so a direction filter would drop genuine canaries and page
   about a healthy system. A chat filter is a different filter, it is separable
   from that one, and it costs nothing, so it is applied.

4. It compares epochs, never formatted clock strings. The two machines read an
   hour apart on the wall clock because the MacBook is on EDT and the Studio is
   on CDT. Their absolute clocks agree to within one second, measured
   2026-08-04, so epoch arithmetic is exact and string comparison would be off
   by 3600 every time.

5. It reports the gap between the two clocks it can see: the epoch the Studio
   wrote into the body and the time this device recorded the row. Every verdict
   carries that number. A canary whose body epoch sits more than
   YMIR_CANARY_MAX_LAG_S behind its own arrival is refused and the scan keeps
   going, so a genuine canary underneath a quoted one is still found. The other
   direction (a body epoch AHEAD of the arrival) is reported and tolerated,
   because that is the two clocks disagreeing and the freshness verdict does
   not depend on the sender's clock at all.

   UNVERIFIED, and the one way this rule could page wrongly: whether a MacBook
   that was asleep for hours records an incoming message under the time it was
   sent or the time it synced. If it is the sync time, a long sleep looks like
   a large positive lag. Nothing here has tested that. The failure names the lag
   in the page and YMIR_CANARY_MAX_LAG_S is the knob, so the wrong direction is
   loud and adjustable rather than silent.

Freshness contract. The sender writes its real launchd interval into the
message as "i=<seconds>", so the window is sized from the cadence in force
rather than from a second copy of that number kept here, which would drift:

    threshold = max(MIN_MAX_AGE_S, cadence + GRACE_S)

The cadence comes from this message, or failing that from the last cadence any
canary stated, which is remembered in the state file. When no canary has ever
stated one, the window is NO_CADENCE_MAX_AGE_S, which sits ABOVE the sender's
own default cadence of 7200s. That floor is deliberate: a window under the send
interval fails a perfectly healthy system for the gap between the two on every
cycle, which is a false page every couple of hours.

Verdicts are pass, fail, or unknown, and unknown is never treated as pass:

  pass     a canary inside the threshold is present in this Mac's chat.db
  fail     a canary used to land here and none has arrived inside the window.
           The Studio's send path is not reaching this device, whatever the
           Studio's own logs claim
  unknown  chat.db could not be read, or the owner's chat is not in it, or no
           canary has ever landed here, or the answer could not be decided.
           Most likely cause of an unreadable chat.db is Full Disk Access
           missing for the interpreter running this file. An unknown never
           counts as a healthy result and always exits 4

"No canary has ever landed here" is unknown and not fail, matching
studio_watch.py, which treats the same condition as unknown because calling it
a failure would be crying wolf about a loop that has not started. On a fresh
install the page is also held for NEVER_GRACE_S so that loading this job before
the Studio's sender does not text him about a half finished deploy. The run
still exits 4 the whole time, so launchctl carries the unknown.

On fail and on a decided unknown it does two things: it alerts through this
Mac's own Messages, and it writes a loud local signal file that survives a dead
alerting path entirely. The local file is the part that still works when the
thing being tested is the ability to tell you anything.

The alert goes through scripts/lib/notify.sh, the one sanctioned sender in this
tree, so this file holds no private copy of the send rules. Only that helper's
"delivered" result takes the long debounce stamp. A failed or wedged page keeps
the short retry window, so an undelivered alert can never buy six hours of
silence the way every existing alert path in this repo used to.

UNVERIFIED, and load bearing: whether this MacBook's venv python holds a
Messages Automation grant. notify.sh sends through it, nothing in the recon
tested a MacBook side grant, and project memory pins grants by path without
saying which machine. If that grant is absent then every page from this file
fails and the loud local file below is the entire output of a bad run. So a
send that does not come back "delivered" is called out by name in the log and
appended to the loud file rather than assumed away.

Exit codes, readable via `launchctl print gui/$(id -u)/com.adept.ymir.canaryverify`:

  0  pass
  3  fail
  4  unknown
  5  internal error

Environment:
  YMIR_CHAT_DB              override the chat.db path
  YMIR_CANARY_MIN_AGE_S     freshness floor in seconds (default 5400)
  YMIR_CANARY_GRACE_S       slack added to the sender's interval (default 900)
  YMIR_CANARY_NO_CADENCE_S  window used when no canary has ever stated its
                            cadence (default 8100, above the sender's own
                            default 7200 plus that grace)
  YMIR_CANARY_NEVER_GRACE_S how long a never-seen canary stays quiet after
                            install before it pages (default 10800)
  YMIR_CANARY_MAX_LAG_S     how far behind its own arrival a body epoch may sit
                            before the row is refused as a copy of a canary
                            rather than a delivery (default 900)
  YMIR_CANARY_ALERT_EVERY_S debounce for a PROVEN delivered alert (default 21600)
  YMIR_CANARY_RETRY_EVERY_S debounce when delivery was never proven (default 3600)
  YMIR_CANARY_LOUD_FILE     override the loud local signal file path
  YMIR_CANARY_TARGET        override the alert recipient
"""
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
STATE = os.path.join(DATA, "canary_verify_state.json")
HOME = os.path.expanduser("~")

CHAT_DB = os.environ.get("YMIR_CHAT_DB") or os.path.join(
    HOME, "Library", "Messages", "chat.db")

# chat.db stores dates as nanoseconds since 2001-01-01 UTC on every macOS that
# matters here. Confirmed live: max(date) 807586004458725632 decodes to
# 2026-08-05 01:26:44 UTC, which matched the newest message in the app.
APPLE_EPOCH = 978307200
NS = 1_000_000_000

NEEDLE = "YMIR-CANARY"
# The blob is an NSAttributedString typedstream that embeds the body as plain
# UTF-8. A UTF-16LE spelling is carried alongside it so an encoding change in a
# future Messages build degrades into a miss we would notice rather than a
# silent one we would not. Each spelling travels WITH the codec used to decode
# the bytes it matched: matching one encoding and decoding another is a
# guaranteed miss, and it was one.
NEEDLE_CODECS = ((NEEDLE.encode("utf-8"), "utf-8"),
                 (NEEDLE.encode("utf-16-le"), "utf-16-le"))
# The exact shape scripts/canary_send.py composes, with LITERAL single spaces.
# \s+ was the bug: it spans newlines and tabs, so the real rule was "the marker,
# then any whitespace, then any 9 to 12 digit number", and this system quotes 10
# digit epochs in prose constantly.
_MARKER = r"YMIR-CANARY (\d{9,12})(?: i=(\d{1,7}))?"
# Anywhere in a string. This is the LENIENT reading and it never counts a
# canary: it is what the outgoing scrub is checked against, and what tells a
# refused row apart from an ordinary message in the log.
MARKER_TOKEN_RE = re.compile(_MARKER)
# The whole string and nothing else. This is the reading that counts a canary.
MARKER_RE = re.compile(r"\A%s\Z" % _MARKER)
# What an outgoing alert says instead of the marker. A space where the real
# marker has a hyphen, so neither pattern above can match it no matter what
# else the sentence says.
SAFE_MARKER = "YMIR CANARY"

MIN_MAX_AGE_S = int(os.environ.get("YMIR_CANARY_MIN_AGE_S", "5400"))
GRACE_S = int(os.environ.get("YMIR_CANARY_GRACE_S", "900"))
# Used ONLY when no canary has ever stated a cadence. It must stay above the
# sender's own default StartInterval of 7200s: a window under the send interval
# reports a failure for the difference on every single cycle of a healthy
# system, which is how a monitor teaches its reader to ignore it.
NO_CADENCE_MAX_AGE_S = int(os.environ.get("YMIR_CANARY_NO_CADENCE_S", "8100"))
NEVER_GRACE_S = int(os.environ.get("YMIR_CANARY_NEVER_GRACE_S", "10800"))
# The largest cadence any canary is allowed to claim. Both sources of a cadence
# are untrusted: one is a state file on disk and one is a string that arrived
# over iMessage. The freshness window is sized from it, so an unbounded cadence
# is a green-forever button: "i=9999999" is 115 days and this check would never
# fail again.
MAX_CADENCE_S = 86400
# How far behind its own arrival a body epoch may sit. The sender composes the
# epoch and hands the text to Messages inside its own 75s deadline, so a live
# canary's lag is seconds. Fifteen minutes is generous against that and still
# refuses a marker copied out of a state file an hour later.
MAX_COMPOSE_LAG_S = int(os.environ.get("YMIR_CANARY_MAX_LAG_S", "900"))
LOOKBACK_S = 7 * 86400          # how far back to look for "when did one last land"
SCAN_LIMIT = 40000              # hard row cap so one query can never run away
DEADLINE_S = 90                 # hard bound on the whole run

ALERT_EVERY_S = int(os.environ.get("YMIR_CANARY_ALERT_EVERY_S", "21600"))
RETRY_EVERY_S = int(os.environ.get("YMIR_CANARY_RETRY_EVERY_S", "3600"))
# Where a page goes when config.json carries no usable chat identifier.
#
# This was the owner's phone number, written into the source: personal data in a
# repository meant to become public, and a silent fallback that would page a
# baked-in number from a machine whose config was never filled in. It is an
# environment variable now, and an absent recipient makes the send UNDELIVERABLE
# and reported, never assumed.
DEFAULT_TARGET = os.environ.get("YMIR_ALERT_TARGET", "").strip()

LOUD_FILE = os.environ.get("YMIR_CANARY_LOUD_FILE") or os.path.join(
    HOME, "Desktop" if os.path.isdir(os.path.join(HOME, "Desktop")) else "",
    "YMIR-CANARY-ALERT.txt")

STATE_FORMAT = "ymir-canary-verify-v1"

EXIT_PASS = 0
EXIT_FAIL = 3
EXIT_UNKNOWN = 4
EXIT_ERROR = 5
_EXIT_FOR = {"pass": EXIT_PASS, "fail": EXIT_FAIL, "unknown": EXIT_UNKNOWN}


def _say(line):
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _human(seconds):
    if seconds is None:
        return "never"
    s = int(seconds)
    if s < 90:
        return "%ds" % s
    if s < 5400:
        return "%dm" % (s // 60)
    if s < 172800:
        return "%dh%02dm" % (s // 3600, (s % 3600) // 60)
    return "%dd" % (s // 86400)


def _load_state():
    try:
        with open(STATE) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except Exception:
        return {}


def _write_state(payload):
    try:
        os.makedirs(DATA, exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=1, sort_keys=True)
        os.replace(tmp, STATE)
    except Exception as e:
        _say("  state write FAILED  %s: %s" % (type(e).__name__, e))


# ------------------------------------------------------------------ reading

class ScopeError(Exception):
    """The owner's chat is not in this chat.db, so the scan looked nowhere."""


# What the last scan saw, beyond the pair it returns. decide() reads it after
# the call. It lives here rather than in the return value because the reader is
# one query per run and because everything in it is diagnostic: the scope the
# scan actually used, the rows it refused and why, and the gap between the body
# epoch and the arrival time.
_LAST_SCAN = {}

_REFUSED_TEXT = {
    "quoted": "a marker quoted inside a longer message",
    "no-epoch": "the marker with no epoch after it",
    "stale-epoch": "a body epoch too far behind its own arrival",
}


def _new_scan():
    return {"scope": "", "rows": 0, "refused": {}, "body_epoch": None,
            "compose_lag_s": None, "worst_stale_lag_s": None}


def _refuse(scan, key):
    scan["refused"][key] = scan["refused"].get(key, 0) + 1


REPLACEMENT = "\ufffd"      # what a byte the codec cannot decode becomes


def _body_char(ch):
    r"""True for a character a message body can hold, False for framing.

    A typedstream's length bytes and class names are C0 controls, and any byte
    that is not valid in the codec that matched decodes to U+FFFD because the
    decode below is "replace". "ignore" was the bug: it deleted framing bytes
    and glued what sat on either side of them into one string, so
    b"no YMIR-CANARY" + b"\x86\x20" + b"1785900000" read as a canary, and so
    did b"YMIR-CANARY\xff\xfe 1785900000".
    """
    if ch == REPLACEMENT:
        return False
    point = ord(ch)
    if point < 0x20:
        return ch in "\t\n\r"
    return point != 0x7f


def _bodies(decoded):
    """The maximal runs of body characters in a decoded field.

    One of these runs is the message somebody actually typed. Anything else in
    a blob is framing.
    """
    out, run = [], []
    for ch in decoded:
        if _body_char(ch):
            run.append(ch)
        elif run:
            out.append("".join(run))
            run = []
    if run:
        out.append("".join(run))
    return out


def _canary_in_body(body):
    """(epoch, interval_s) if this string IS a canary, else None.

    The whole string has to be the marker. A substring does not count.
    scripts/canary_send.py composes the marker and sends nothing else, so a
    marker with prose or JSON around it is a copy of a canary and never one.
    This is the rule that stops the check from reading Ymir's own answer about
    the canary as proof the canary arrived.
    """
    m = MARKER_RE.match((body or "").strip())
    if not m:
        return None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def _marker_from(raw):
    """(epoch, interval_s) for the first marker shaped token in a field.

    The LENIENT reading. It answers "does a marker token appear anywhere in
    here", which is the question the outgoing scrub has to be checked against,
    and it is deliberately not the question that counts a canary.
    _canary_from_field is that one.
    """
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        for needle, codec in NEEDLE_CODECS:
            if data.find(needle) < 0:
                continue
            m = MARKER_TOKEN_RE.search(data.decode(codec, "replace"))
            if m:
                return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)
        return None
    m = MARKER_TOKEN_RE.search(raw if isinstance(raw, str) else str(raw))
    if not m:
        return None
    return int(m.group(1)), (int(m.group(2)) if m.group(2) else None)


def _canary_from_field(raw):
    """((epoch, interval_s) or None, reason or None) for one field.

    The reason is why a field that carries the marker is not a canary. The
    caller counts it once per row rather than once per field, because
    message.text and attributedBody hold the same message twice.

    message.text holds the body on its own, so the whole-message rule applies
    to it directly. A UTF-8 blob holds the body between framing bytes, so the
    rule applies to the run of body characters the body sits in.

    What the blob rule rests on, measured here 2026-08-05 across 400 messages
    in the owner's chat: a body under 128 bytes sits directly behind a single
    byte holding its length and directly in front of 0x86, which is not a legal
    UTF-8 start byte and so decodes to U+FFFD. A canary body is under 32 bytes,
    which puts its length byte under 0x20, so both ends of the run are framing
    that cannot be confused with text. scripts/canary_send.py refuses to send a
    body of 32 bytes or more for exactly this reason, and it says so. If that
    ever stops holding, the run picks up the length byte, the marker stops
    counting, and this check pages that no canary has landed. That is the
    direction the failure belongs in: loud and wrong rather than quiet and
    green.

    None of it holds for the UTF-16LE spelling of a blob, whose framing decodes
    to ordinary letters. That path is accepted on the shape and the epoch alone
    and it is the weakest of the three. No Messages build on this Mac has
    produced one (400 of 400 sampled bodies were plain UTF-8 inside the blob),
    and a UTF-8 body cannot reach that path because it does not contain the
    UTF-16LE spelling of the marker.
    """
    if raw is None:
        return None, None
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    else:
        data = (raw if isinstance(raw, str) else str(raw)).encode("utf-8", "ignore")
    reason = None
    for needle, codec in NEEDLE_CODECS:
        if data.find(needle) < 0:
            continue
        decoded = data.decode(codec, "replace")
        if codec != "utf-8":
            got = _marker_from(decoded)
            if got:
                return got, None
            reason = reason or "no-epoch"
            continue
        for run in _bodies(decoded):
            if NEEDLE not in run:
                continue
            got = _canary_in_body(run)
            if got:
                return got, None
            why = "quoted" if _marker_from(run) else "no-epoch"
            reason = why if why == "quoted" else (reason or why)
    return None, reason


def _canary_row(text, blob, landed, scan):
    """(epoch, interval_s) if this row is a live canary, else None.

    The epoch check lives here because it needs both clocks: the epoch the
    Studio wrote into the body, and the time this device recorded the row. A
    body epoch far BEHIND the arrival is either a marker composed somewhere
    else and repeated later, which is exactly what a quoted one is, or a
    message that sat undelivered for that long, which is not a healthy canary
    either. Such a row is refused and the scan keeps going, so a genuine canary
    sitting underneath a quoted one is still found and still passes.

    The other direction is reported and tolerated. A body epoch AHEAD of the
    arrival is the two machines disagreeing about the time, and the freshness
    verdict does not depend on the sender's clock: it is measured from arrival.
    """
    got = None
    reasons = []
    for raw in (text, blob):
        found, why = _canary_from_field(raw)
        if found:
            got = found
            break
        if why:
            reasons.append(why)
    if got is None:
        if reasons:
            _refuse(scan, "quoted" if "quoted" in reasons else reasons[0])
        return None
    epoch, interval = got
    lag = landed - epoch
    if lag > MAX_COMPOSE_LAG_S:
        _refuse(scan, "stale-epoch")
        worst = scan.get("worst_stale_lag_s")
        scan["worst_stale_lag_s"] = lag if worst is None else max(worst, lag)
        return None
    scan["body_epoch"] = epoch
    scan["compose_lag_s"] = round(lag, 1)
    return epoch, interval


_SCOPED_SQL = (
    "SELECT m.date, m.text, m.attributedBody FROM message m "
    "JOIN chat_message_join j ON j.message_id = m.ROWID "
    "JOIN chat c ON c.ROWID = j.chat_id "
    "WHERE m.date > ? AND (c.chat_identifier = ? OR c.guid LIKE ?) "
    "ORDER BY m.date DESC LIMIT ?")

_UNSCOPED_SQL = (
    "SELECT date, text, attributedBody FROM message "
    "WHERE date > ? ORDER BY date DESC LIMIT ?")


def _scope(conn, target, since_ns):
    """(sql, params, description) for a scan of the owner's chat only.

    The query used to be "any message in any conversation from anyone", which
    made every other chat on this Mac part of the evidence for whether the
    Studio can reach it. Measured here 2026-08-05: the owner's chat is one row,
    chat_identifier '+15550100', guid 'any;-;+15550100', so both spellings
    are matched.

    A database with no chat_message_join table is not a Messages database. The
    scan falls back to unscoped there rather than failing, and the scope it
    actually used is recorded in the state file and named in the detail, so a
    run that could not scope never reads as one that did.
    """
    have = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('chat', 'chat_message_join')")}
    if not {"chat", "chat_message_join"} <= have:
        return (_UNSCOPED_SQL, (since_ns, SCAN_LIMIT),
                "unscoped, this database has no chat_message_join table")
    like = "%;-;" + target
    found = conn.execute(
        "SELECT COUNT(*) FROM chat WHERE chat_identifier = ? OR guid LIKE ?",
        (target, like)).fetchone()[0]
    if not found:
        raise ScopeError(
            "this Mac's chat.db holds no chat for %s, so this run had nowhere "
            "to look for a canary. That is a misconfigured recipient and not a "
            "delivery failure, and this check cannot tell them apart from the "
            "outside. Set YMIR_CANARY_TARGET, or imessage.chat_identifier in "
            "config.json, to the chat the Studio sends to." % target)
    return (_SCOPED_SQL, (since_ns, target, like, SCAN_LIMIT),
            "the owner's chat only (%s)" % target)


def _newest_canary(since_unix):
    """Newest canary at or after since_unix, in the owner's chat.

    Returns (unix_seconds, interval_s) or (None, None), and fills _LAST_SCAN
    with what it saw on the way. Raises on a read problem, and ScopeError when
    the owner's chat is not in this database, so the caller reports unknown
    rather than guessing.
    """
    scan = _LAST_SCAN
    scan.clear()
    scan.update(_new_scan())
    since_ns = int(since_unix - APPLE_EPOCH) * NS
    conn = sqlite3.connect("file:%s?mode=ro" % CHAT_DB, uri=True)
    try:
        sql, params, scope = _scope(conn, _target(), since_ns)
        scan["scope"] = scope
        # bytes for every text column: the marker scan is then one code path
        # for message.text and for the attributedBody blob.
        conn.text_factory = bytes
        for date_ns, text, blob in conn.execute(sql, params):
            scan["rows"] += 1
            # date_ns is when this device recorded the message, and it is the
            # honest arrival time. The epoch inside the body is when the Studio
            # composed it. Freshness uses arrival, and the gap between the two
            # is checked and reported.
            landed = (date_ns / float(NS)) + APPLE_EPOCH
            got = _canary_row(text, blob, landed, scan)
            if got is None:
                continue
            return landed, got[1]
        return None, None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ------------------------------------------------------------------ alerting

def _target():
    env = (os.environ.get("YMIR_CANARY_TARGET") or "").strip()
    if env:
        return env
    try:
        with open(os.path.join(ROOT, "config.json")) as f:
            got = json.load(f)
        chat = ((got.get("imessage") or {}).get("chat_identifier") or "").strip()
    except Exception:
        chat = ""
    if chat and not chat.startswith("PUT-"):
        return chat
    return DEFAULT_TARGET


NOTIFY_SH = os.path.join(ROOT, "scripts", "lib", "notify.sh")
# One line of bash: source the shared sender, call it, let its single result
# word reach our stdout. $0 is a placeholder so the real arguments start at $1.
_NOTIFY_BASH = '. "$1/scripts/lib/notify.sh" || exit 9; ymir_notify_send "$1" "$2" "$3"'


def _no_marker(text):
    """Neutralise the canary marker in anything on its way into the chat.

    The alert this script sends goes to the same chat it reads. A body carrying
    the literal marker becomes evidence on the next run, so the check would
    read its own alarm as proof of delivery. The reader already refuses a
    marker that is not the whole message and refuses an epoch that does not
    match the arrival; this is another independent rule, applied at the one
    point every outgoing string passes through.

    The second line is belt and braces at that same choke point. Replacing the
    hyphen is what makes the token unmatchable, so nothing should survive it. If
    a future edit ever lets a whole marker shaped token through, it is redacted
    here rather than sent into the evidence.
    """
    out = (text or "").replace(NEEDLE, SAFE_MARKER)
    return MARKER_TOKEN_RE.sub("[canary marker redacted]", out)


def _send_alert(target, body):
    """Return delivered, failed, hung, or unknown. Never raises.

    The send goes through scripts/lib/notify.sh, the one sanctioned shell
    sender in this tree. Reusing it rather than writing a second sender here
    matters: it is the file that carries the rules learned from the 205
    undelivered pages, and a private copy of a sender is how those rules drift
    back out of one call site at a time.

    Its contract is one word on stdout, "delivered" only for a confirmed send.
    Anything this function cannot classify comes back as "unknown", and only
    "delivered" is ever allowed to take the long debounce stamp below.
    """
    body = _no_marker(body)
    if not os.path.exists(NOTIFY_SH):
        _say("  send            no sender at %s" % NOTIFY_SH)
        return "unknown"
    venv_py = os.path.join(ROOT, ".venv", "bin", "python")
    if not os.environ.get("YMIR_NOTIFY_SENDER") and not os.access(venv_py, os.X_OK):
        # Say it before the attempt. notify.sh refuses to fall back to another
        # interpreter because the Automation grant is path pinned, so this is a
        # dead channel and the loud file is the only output this run has.
        _say("  send            %s is missing, so this Mac has no sanctioned "
             "sender and no page can leave it" % venv_py)
    try:
        proc = subprocess.run(
            ["/bin/bash", "-c", _NOTIFY_BASH, "notify", ROOT, target, body],
            capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        # notify.sh bounds itself with a perl alarm, so reaching this means the
        # bound itself did not hold. Treat it as a wedge, never as a delivery.
        return "hung"
    except Exception as e:
        _say("  send            raised %s: %s" % (type(e).__name__, e))
        return "unknown"
    err = (proc.stderr or "").strip()
    if err:
        _say("  send stderr     %s" % err.splitlines()[-1][:160])
    out = (proc.stdout or "").strip().splitlines()
    word = out[-1].strip() if out else ""
    if word in ("delivered", "failed", "hung"):
        return word
    _say("  send            unrecognised result %r (rc=%d)" % (word, proc.returncode))
    return "unknown"


def _write_loud(verdict, detail):
    # This file never enters chat.db, so it is the one place the real marker
    # can be spelled out. Every string that goes into a message keeps it out,
    # which is why the text of the alert itself never names it.
    try:
        with open(LOUD_FILE, "w") as f:
            f.write(
                "YMIR CANARY ALERT\n"
                "=================\n"
                "written %s\n"
                "verdict %s\n"
                "%s\n\n"
                "The Mac Studio sends a message marked YMIR-CANARY plus an\n"
                "epoch to %s every couple of hours. This MacBook reads its own\n"
                "Messages database and checks that the message actually landed.\n"
                "It has not landed.\n\n"
                "This file exists because the alerting path is the thing under\n"
                "test, so a text saying the same thing may never reach you.\n\n"
                "Where to look:\n"
                "  Studio  ~/ymir/data/canary_state.json  and  data/canary.log\n"
                "  MacBook %s\n"
                "  MacBook %s\n\n"
                "The file is removed automatically on the first run that sees a\n"
                "fresh canary again.\n"
                % (time.strftime("%F %T %Z"), verdict, detail, _target(),
                   STATE, os.path.join(DATA, "canaryverify.log")))
        return True
    except Exception as e:
        _say("  loud file write FAILED  %s: %s" % (type(e).__name__, e))
        return False


def _append_loud(line):
    """Add a line to the loud file. Best effort, never raises."""
    try:
        if not os.path.exists(LOUD_FILE):
            return False
        with open(LOUD_FILE, "a") as f:
            f.write(line if line.endswith("\n") else line + "\n")
        return True
    except Exception:
        return False


def _clear_loud():
    try:
        if os.path.exists(LOUD_FILE):
            os.remove(LOUD_FILE)
    except Exception:
        pass


# ---------------------------------------------------------------------- run

def _on_deadline(signum, frame):
    _say("  verdict        unknown  (run exceeded %ds)" % DEADLINE_S)
    _write_state({
        "format": STATE_FORMAT,
        "checked_at": time.time(),
        "verdict": "unknown",
        "detail": "the chat.db read did not finish within %ds" % DEADLINE_S,
        "chat_db": CHAT_DB,
    })
    os._exit(EXIT_UNKNOWN)


def _pos_int(value):
    """A positive int, or None. State files are read, so nothing is trusted."""
    try:
        got = int(value)
    except (TypeError, ValueError):
        return None
    return got if got > 0 else None


def _pos_float(value):
    try:
        got = float(value)
    except (TypeError, ValueError):
        return None
    return got if got > 0 else None


def _cadence(value):
    """A cadence this check is willing to size its window from, or None.

    Both sources are untrusted. One is a state file on disk and one is a token
    that arrived over iMessage, and the window is computed from it, so an
    unbounded cadence is a green forever button: "i=9999999" is 115 days.
    """
    got = _pos_int(value)
    if got is None or got > MAX_CADENCE_S:
        return None
    return got


def _lag_note(lag_s):
    """How the body epoch and the arrival time compare, in words.

    Both numbers are always available on a canary and the gap between them is
    the difference between "the Studio composed this seconds ago" and "this is
    a copy of something composed a long time ago", so every verdict carries it.
    """
    if lag_s is None:
        return "no body epoch was recorded"
    if lag_s >= 0:
        return "composed %s before it landed" % _human(lag_s)
    return ("the sender's clock reads %s ahead of this one, and the window is "
            "measured from arrival so the verdict does not move with it"
            % _human(-lag_s))


def _refused_note(scan):
    """What the scan threw away, or "" when it threw nothing away.

    A refused row is the interesting case: it means something in that chat
    looks like a canary and is not one. Saying so is what separates this from a
    check that quietly reports nothing at all.
    """
    refused = scan.get("refused") or {}
    total = sum(refused.values())
    if not total:
        return ""
    parts = []
    for key in sorted(refused):
        parts.append("%d with %s" % (refused[key], _REFUSED_TEXT.get(key, key)))
    worst = scan.get("worst_stale_lag_s")
    tail = ""
    if worst:
        tail = " The furthest behind was %s older than its own arrival." % _human(worst)
    return (" %d message(s) there carry the marker and none is a canary: %s.%s"
            % (total, ", ".join(parts), tail))


def _scope_note(scan):
    """A note when the scan could not be scoped to his chat, else ""."""
    scope = scan.get("scope") or ""
    if scope.startswith("unscoped"):
        return " This run was %s, so every conversation on this Mac counted." % scope
    return ""


def decide(prior=None):
    """Return (verdict, detail, facts). Never raises.

    prior is the last run's state. It carries two things this run cannot
    observe on its own: the cadence some earlier canary stated, and whether a
    canary has ever landed here at all. The second is what separates "the
    Studio's send path stopped reaching this device" from "this loop has not
    started yet", and those two want opposite verdicts.

    Every verdict carries what the scan actually did: which chat it looked in,
    how many rows it read, how many rows carried the marker and were refused
    with the reason, and the gap between the body epoch and the arrival time.
    Those go into facts, so they reach the state file, the log, the loud local
    file and the page. A refusal is the interesting case, because it means
    something in that chat looks like a canary and is not one.
    """
    now = time.time()
    if prior is None:
        prior = _load_state()
    remembered = _cadence(prior.get("sender_interval_s"))
    facts = {"chat_db": CHAT_DB, "checked_at": now,
             "interpreter": sys.executable,
             "sender_interval_s": remembered}

    if not os.path.exists(CHAT_DB):
        return "unknown", "chat.db is not at %s" % CHAT_DB, facts

    # Cleared here rather than trusted from the last call, so a reader that
    # never ran leaves no diagnostics behind for this run to report as its own.
    _LAST_SCAN.clear()
    try:
        landed, interval = _newest_canary(now - LOOKBACK_S)
    except ScopeError as e:
        return "unknown", str(e), facts
    except sqlite3.Error as e:
        # "authorization denied" and "unable to open database file" both land
        # here and both mean the same thing in practice: this interpreter has
        # no Full Disk Access. Name the binary so the grant can be made without
        # guessing which one to add.
        # /usr/bin/python3 is a shim that re-execs the Command Line Tools
        # interpreter, so name both paths. Granting either one in System
        # Settings covers this job, and guessing which is which under TCC is
        # not something to leave to whoever reads the alert at 3am.
        real = os.path.realpath(sys.executable or "")
        which = sys.executable or "?"
        if real and real != which:
            which = "%s (which is really %s)" % (which, real)
        return "unknown", (
            "cannot read chat.db (%s: %s). Grant Full Disk Access to %s in "
            "System Settings, Privacy and Security. An ssh session has no FDA "
            "at all, so this check only works as a LaunchAgent."
            % (type(e).__name__, e, which)), facts
    except Exception as e:
        return "unknown", "chat.db read failed: %s: %s" % (type(e).__name__, e), facts

    scan = dict(_LAST_SCAN)
    extra = _refused_note(scan) + _scope_note(scan)
    facts["chat_scope"] = scan.get("scope") or "not reached"
    facts["rows_scanned"] = scan.get("rows")
    facts["marker_rows_refused"] = dict(scan.get("refused") or {})
    facts["body_epoch"] = scan.get("body_epoch")
    facts["compose_lag_s"] = scan.get("compose_lag_s")

    # The cadence in force, best evidence first: what this message states, then
    # what the last readable canary stated. With neither, the window falls back
    # to a floor that sits ABOVE the sender's default interval, never under it.
    stated = _cadence(interval)
    cadence = stated or remembered
    if cadence:
        threshold = max(MIN_MAX_AGE_S, cadence + GRACE_S)
        source = "stated by this canary" if stated else "last cadence seen"
    else:
        threshold = NO_CADENCE_MAX_AGE_S
        source = "fallback, no canary has stated a cadence"
    facts["threshold_s"] = threshold
    facts["sender_interval_s"] = cadence
    facts["cadence_source"] = source

    if landed is None:
        facts["age_s"] = None
        last_pass = _pos_float(prior.get("last_pass_at"))
        if last_pass:
            facts["never_seen"] = False
            return "fail", (
                "no canary has arrived in this Mac's chat.db in the last %s, "
                "and one was confirmed here %s ago. The Studio's send path is "
                "not reaching this device.%s"
                % (_human(LOOKBACK_S), _human(now - last_pass), extra)), facts
        facts["never_seen"] = True
        return "unknown", (
            "no canary has ever been seen in this Mac's chat.db. Either the "
            "Studio's sender is not installed yet or it has never reached this "
            "device, and this check cannot tell those apart. It stays unknown "
            "until one canary lands once, because calling it a delivery "
            "failure would be crying wolf about a loop that has not started.%s"
            % extra), facts

    age = now - landed
    lag = scan.get("compose_lag_s")
    facts["age_s"] = round(age, 1)
    facts["landed_at"] = landed
    facts["never_seen"] = False
    if age <= threshold:
        return "pass", "newest canary %s old, window %s (%s), %s.%s" % (
            _human(age), _human(threshold), source, _lag_note(lag), extra), facts
    return "fail", (
        "the newest canary is %s old and the window is %s (%s), %s. The "
        "Studio's send path is not reaching this device, whatever the Studio's "
        "own logs say.%s"
        % (_human(age), _human(threshold), source, _lag_note(lag), extra)), facts


def main():
    signal.signal(signal.SIGALRM, _on_deadline)
    signal.alarm(DEADLINE_S)

    prior = _load_state()
    was_bad = prior.get("verdict") in ("fail", "unknown")

    _say("=== ymir canary verify %s ===" % time.strftime("%F %T"))
    _say("  chat.db        %s" % CHAT_DB)

    verdict, detail, facts = decide(prior)
    _say("  verdict        %s" % verdict)
    _say("  detail         %s" % detail)

    signal.alarm(0)

    # How long this Mac has been in the "no canary has ever landed" state. It
    # starts on the first run that sees it and clears the moment one lands.
    never = bool(facts.get("never_seen"))
    first_missing = _pos_float(prior.get("first_missing_at")) if never else None
    if never and first_missing is None:
        first_missing = time.time()

    record = dict(facts)
    record.update({
        "format": STATE_FORMAT,
        "verdict": verdict,
        "detail": detail,
        "first_missing_at": first_missing,
        "last_alert_at": prior.get("last_alert_at"),
        "last_alert_proved": prior.get("last_alert_proved"),
        "last_alert_status": prior.get("last_alert_status"),
        "last_pass_at": (facts.get("checked_at") if verdict == "pass"
                         else prior.get("last_pass_at")),
    })

    # A canary that has never landed is held quiet for a while after install,
    # because loading this job before the Studio's sender is a normal minute of
    # a deploy and not an outage. The run still exits 4 the whole time, the log
    # says exactly what it is waiting for, and the moment the grace runs out it
    # pages like any other unknown.
    waiting = never and (time.time() - first_missing) < NEVER_GRACE_S

    body = None
    if verdict == "pass":
        _clear_loud()
        if was_bad:
            body = "✅ Ymir canary: delivery confirmed again. %s [canary.verify]" % detail
    elif waiting:
        _say("  waiting        no canary has landed here yet. Holding the page "
             "for another %s in case the Studio's sender is still being "
             "installed. This run exits %d, so launchctl carries the unknown."
             % (_human(NEVER_GRACE_S - (time.time() - first_missing)),
                EXIT_UNKNOWN))
    else:
        _write_loud(verdict, detail)
        tag = "no delivery" if verdict == "fail" else "cannot verify"
        body = "⚠️ Ymir canary: %s. %s [canary.verify/%s]" % (tag, detail, verdict)

    if body:
        # Debounce, and only ever on a send this script can prove went out. A
        # stamp written for an undelivered page is how a real problem bought
        # six hours of silence in every existing alert path in this tree.
        last = prior.get("last_alert_at") or 0
        window = ALERT_EVERY_S if prior.get("last_alert_proved") else RETRY_EVERY_S
        due = (time.time() - float(last)) >= window
        # A recovery is worth exactly one message and is never suppressed by a
        # window sized for a repeating failure.
        if verdict == "pass" or due:
            status = _send_alert(_target(), body)
            record["last_alert_status"] = status
            _say("  alert          %s  (%s)" % (status, _no_marker(body)[:110]))
            if status != "delivered":
                # Say what is actually unknown here. Whether this Mac's venv
                # python holds a Messages Automation grant is UNVERIFIED, and
                # if it does not then this channel is dead and the loud file is
                # the whole output of the run.
                note = ("the page came back %s, so he was NOT told by text. "
                        "Whether this Mac's venv python holds a Messages "
                        "Automation grant is unverified, and a missing grant "
                        "looks exactly like this." % status)
                _say("  send warning   %s" % note)
                _append_loud("send status: %s. %s" % (status, note))
            if status == "delivered" and verdict == "pass":
                # A delivered RECOVERY must not arm the failure window. These
                # two messages mean opposite things and sharing one slot lets
                # good news silence bad news: confirm delivery at 09:00, lose
                # the send path again at 09:30, and the 10:00 run computes
                # 3600 >= 21600 as false and says nothing for six hours. The
                # window exists to stop a REPEATING failure page, so a
                # recovery clears it and the next real outage pages at once.
                record["last_alert_at"] = None
                record["last_alert_proved"] = None
            elif status == "delivered":
                record["last_alert_at"] = time.time()
                record["last_alert_proved"] = True
            elif verdict != "pass":
                # Unproven. Take a stamp so a dead send path does not text on
                # every run. Take it against the short retry window, so the
                # next attempt is an hour away and never six.
                record["last_alert_at"] = time.time()
                record["last_alert_proved"] = False
        else:
            _say("  alert          debounced (%s left of %s)" % (
                _human(window - (time.time() - float(last))), _human(window)))

    if verdict != "pass" and not waiting:
        _say("  loud file      %s" % LOUD_FILE)

    _write_state(record)
    return _EXIT_FOR.get(verdict, EXIT_ERROR)


if __name__ == "__main__":
    try:
        code = main()
    except Exception as e:
        _say("  verdict        unknown  %s: %s" % (type(e).__name__, e))
        _write_state({
            "format": STATE_FORMAT,
            "checked_at": time.time(),
            "verdict": "unknown",
            "detail": "%s: %s" % (type(e).__name__, e),
            "chat_db": CHAT_DB,
        })
        code = EXIT_ERROR
    sys.exit(code)
