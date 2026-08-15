"""iMessage transport — async wrapper over the proven Jarvis chat.db code.

Read-only chat.db polling (Full Disk Access required), attributedBody
decode, self/handle modes, last-seen rowid state, loop-prevention marker,
AppleScript send. Polling and sending run in the thread pool so the event
loop never blocks on SQLite or osascript.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import tempfile
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .. import log
from ..audit import emit as audit_emit, sha256_hex
from ..backoff import Backoff
from ..config import DATA, Config
from ..events import Message, Reply
from ..integrity import load_json_state, quarantine_file
from .. import voice

_log = log.get("imessage")

CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
STATE = DATA / "imessage.state.json"

REPLY_MARKER = "⚡"
REPLY_GLYPHS = ("⚡", "🤖", "🎬", "▶", "📺", "💵", "🔎", "⚠", "✅", "❌", "⏳", "⏹")
MAX_QUERY_LEN = 4000
# Replay guard: how many processed-message guids to remember. Messages-in-
# iCloud re-syncs can re-INSERT old messages as brand-new rows (observed
# 2026-07-22: a day's messages came back at higher ROWIDs and got double
# replies), so the rowid cursor alone is not a message identity. Each
# re-inserted copy carries the ORIGINAL message's guid, so guid membership
# catches exactly the replay. Coverage math: EVERY consumed row records a
# guid — the owner's requests, Ymir's own ⚡ replies, proactive
# notifications, and filtered rows alike — so one exchange burns ~2 slots.
# 2000 therefore covers ~1000 exchanges, a full re-synced day with slack
# to spare (the old cap of 800 covered only ~400 exchanges, and a re-sync
# batch that overflowed it phase-locked eviction with replay order —
# see _batch_evicted).
SEEN_GUIDS_CAP = 2000


class IMessageError(Exception):
    pass


# ------------------------------------------------------------------ club chat
#
# A club/board GROUP chat is an ADDITIONAL read scope with its own handler. It
# is NOT handed to the dispatcher: `Dispatcher.handle` writes every inbound
# message into memory.db (feeding facts extraction and the nightly rollups)
# and can route to ~53 plugins. A friends' group chat must reach none of that,
# so its rows go to `club_handler` — the guestweb precedent, where untrusted
# traffic is never given the router at all. With no `clubroom` block
# configured, every function below returns empty and this transport behaves
# exactly as it did before.


def club_chat_ids(cfg) -> tuple[str, ...]:
    """chat_identifier(s) whose rows belong to the club mini-dispatcher."""
    try:
        extras = getattr(cfg, "extras", None) or {}
        block = extras.get("clubroom") if isinstance(extras, dict) else None
        if not isinstance(block, dict) or block.get("enabled") is not True:
            return ()
        ident = str(block.get("chat_identifier") or "").strip()
        return (ident,) if ident else ()
    except Exception:  # noqa: BLE001 — bad config must never break polling
        return ()


def club_send_target(cfg) -> str:
    """The AppleScript `chat id` to send a club reply to.

    Group chats are not `participant`s: Messages addresses them by chat id
    (`iMessage;+;chat123…`, the `chat.guid` column). `chat_guid` in config is
    authoritative; otherwise it is derived from the identifier, which is the
    shape macOS uses for a group.
    """
    try:
        extras = getattr(cfg, "extras", None) or {}
        block = extras.get("clubroom") if isinstance(extras, dict) else None
        if not isinstance(block, dict) or block.get("enabled") is not True:
            return ""
        guid = str(block.get("chat_guid") or "").strip()
        if guid:
            return guid
        ident = str(block.get("chat_identifier") or "").strip()
        return f"iMessage;+;{ident}" if ident.startswith("chat") else ident
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------- chat.db read


def db_connect() -> sqlite3.Connection:
    if not CHAT_DB.exists():
        raise IMessageError(f"{CHAT_DB} not found")
    try:
        # check_same_thread=False: the connection is created and used inside
        # the TaskManager thread pool, which may hand it to different worker
        # threads. Access is serialized by the poll loop (one fetch at a
        # time, awaited), and the connection is read-only.
        return sqlite3.connect(
            f"file:{CHAT_DB}?mode=ro", uri=True, check_same_thread=False
        )
    except sqlite3.OperationalError as e:
        raise IMessageError(
            f"could not open chat.db ({e}) — grant Full Disk Access to the "
            "program running Ymir (System Settings ▸ Privacy & Security)."
        ) from e


def max_rowid(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0])


def _decode_attributed_body(blob: bytes | None) -> str | None:
    """Best-effort text extraction from the typedstream in attributedBody."""
    if not blob:
        return None
    try:
        i = blob.find(b"NSString")
        if i == -1:
            return None
        plus = blob.find(b"\x2b", i + len(b"NSString"))
        if plus == -1:
            return None
        j = plus + 1
        if j >= len(blob):
            return None
        length = blob[j]
        j += 1
        if length == 0x81:
            length = int.from_bytes(blob[j:j + 2], "little")
            j += 2
        elif length == 0x82:
            length = int.from_bytes(blob[j:j + 4], "little")
            j += 4
        elif length >= 0x80:
            return None
        text = blob[j:j + length].decode("utf-8", errors="replace").strip()
        return text or None
    except Exception:
        return None


def _attachments_for(conn: sqlite3.Connection, message_rowid: int) -> list[str]:
    sql = """
        SELECT a.filename
        FROM attachment a
        JOIN message_attachment_join maj ON maj.attachment_id = a.ROWID
        WHERE maj.message_id = ?
        ORDER BY a.ROWID ASC
    """
    out: list[str] = []
    for (filename,) in conn.execute(sql, (message_rowid,)):
        if not filename:
            continue
        p = Path(str(filename)).expanduser()
        if p.exists():
            out.append(str(p.resolve()))
    return out


def _has_thread_column(conn: sqlite3.Connection) -> bool:
    """Whether this chat.db exposes `message.thread_originator_guid` (the
    inline-reply link, macOS 11+). Probed rather than assumed so an older or
    unexpected schema degrades to "no threading signal" instead of breaking
    the whole poll query."""
    try:
        return any(r[1] == "thread_originator_guid"
                   for r in conn.execute("PRAGMA table_info(message)"))
    except sqlite3.Error:
        return False


def fetch_new(conn: sqlite3.Connection, cfg: Config, after_rowid: int) -> list[dict]:
    im = cfg.imessage
    params: list = [after_rowid]
    where = [
        "m.ROWID > ?",
        "(m.associated_message_type = 0 OR m.associated_message_type IS NULL)",
        "m.item_type = 0",
    ]
    # The mode predicate is built into its own list so an optional club-chat
    # scope can be OR'd alongside it. With no club configured this collapses to
    # exactly the single predicate it has always been.
    scope: list[str] = []
    if im.mode == "self":
        if not im.chat_identifier:
            raise IMessageError('self mode needs imessage.chat_identifier in config')
        scope.append("c.chat_identifier = ?")
        params.append(im.chat_identifier)
    elif im.mode == "handle":
        allow = [h for h in im.allow_from if h]
        if not allow:
            raise IMessageError("handle mode needs a non-empty imessage.allow_from")
        scope.append(f"h.id IN ({','.join('?' * len(allow))})")
        params.extend(allow)
    else:
        raise IMessageError(f"unknown imessage.mode {im.mode!r}")
    club = club_chat_ids(cfg)
    if club:
        scope.append(f"c.chat_identifier IN ({','.join('?' * len(club))})")
        params.extend(club)
    where.append("(" + " OR ".join(scope) + ")")

    # Inline-reply origin: only selected when a club chat is configured (it is
    # the one place "did someone reply to MY message" is consulted), and only
    # when the schema has the column.
    thread_sel = ("m.thread_originator_guid"
                  if club and _has_thread_column(conn) else "NULL")
    sql = f"""
        SELECT m.ROWID, m.guid, m.text, m.attributedBody, m.is_from_me,
               c.chat_identifier, {thread_sel}
        FROM message m
        JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
        JOIN chat c ON c.ROWID = cmj.chat_id
        LEFT JOIN handle h ON h.ROWID = m.handle_id
        WHERE {' AND '.join(where)}
        ORDER BY m.ROWID ASC
    """
    out = []
    for (rowid, guid, text, attributed, is_from_me, chat_ident,
         thread_origin) in conn.execute(sql, params):
        body = (text or "").strip() or _decode_attributed_body(attributed)
        out.append({
            "rowid": int(rowid),
            "guid": guid,
            "text": body,
            "is_from_me": bool(is_from_me),
            "chat_identifier": chat_ident,
            "thread_origin": thread_origin,
            "attachments": _attachments_for(conn, int(rowid)),
        })
    return out


def looks_like_own_reply(text: str | None) -> bool:
    t = (text or "").lstrip()
    return bool(t) and t[0] in REPLY_GLYPHS


def is_request(row: dict, cfg: Config) -> bool:
    text = (row.get("text") or "").strip()
    if not text and not row.get("attachments"):
        return False
    if looks_like_own_reply(text):
        return False
    if text and len(text) > MAX_QUERY_LEN:
        return False
    if cfg.imessage.mode == "self":
        return bool(row.get("is_from_me"))
    return not row.get("is_from_me")


# ------------------------------------------------------------------- sending

_SEND_TEXT = '''
on run argv
  set theText to item 1 of argv
  set theTarget to item 2 of argv
  tell application "Messages"
    set theService to 1st service whose service type = iMessage
    set theBuddy to participant theTarget of theService
    send theText to theBuddy
  end tell
end run
'''

_SEND_FILE = '''
on run argv
  set thePath to item 1 of argv
  set theTarget to item 2 of argv
  tell application "Messages"
    set theService to 1st service whose service type = iMessage
    set theBuddy to participant theTarget of theService
    send (POSIX file thePath) to theBuddy
  end tell
end run
'''


# Outcome vocabulary for a text send. "hung" is deliberately its own value and
# not a flavour of "failed": a send that never returned means Messages.app's
# Apple Events path is wedged, which no retry and no daemon restart clears. It
# is a reportable state of the machine, not a transient. These strings are also
# what lands in the audit `result` column, so a hung send is queryable on its
# own (SELECT ... WHERE result='hung') and a query that wants every bad send
# must ask for result IN ('failed','hung').
SEND_OK = "ok"
SEND_FAILED = "failed"
SEND_HUNG = "hung"

# How long a text send may block before it is declared hung. Observed
# 2026-08-04: Messages wedged such that every service enumeration blocked
# forever, and osascript sat in the send until this bound killed it.
SEND_TIMEOUT_S = 30


@dataclass(frozen=True)
class SendResult:
    """What one send attempt actually did.

    Truthy only when the send went out, so `if not result:` covers both a
    failure and a wedge. Read `.status` when the two need to be told apart.
    """

    status: str            # SEND_OK | SEND_FAILED | SEND_HUNG
    detail: str = ""       # one line, safe to log (never the message body)

    @property
    def ok(self) -> bool:
        return self.status == SEND_OK

    @property
    def hung(self) -> bool:
        return self.status == SEND_HUNG

    def __bool__(self) -> bool:
        return self.ok

    def __str__(self) -> str:
        return f"{self.status}: {self.detail}" if self.detail else self.status


def send_text_result(target: str, body: str, *, marker: bool = True) -> SendResult:
    """Send a text and report the outcome in full: ok, failed, or hung.

    This is the richer sibling of `send_text`, which keeps the plain bool
    contract its existing callers were written against. A timeout used to
    escape as `subprocess.TimeoutExpired`, so every caller either crashed or
    swallowed it and the wedge was invisible in the audit log. It is now
    caught, audited under its own result, and returned.

    Errors other than a timeout (OSError, a missing osascript) still propagate
    unchanged. Those are broken-environment bugs, not send outcomes.
    """
    # The ⚡ marker exists only so the self-mode poller can tell Ymir's own
    # sends from the owner's messages (looks_like_own_reply). A message to a
    # third party lands in a chat that is never polled, so the marker serves no
    # purpose there and would just be visible noise, so callers texting someone
    # other than the owner pass marker=False.
    if marker and body and not looks_like_own_reply(body):
        body = f"{REPLY_MARKER} {body}"
    # Audit fingerprint only (length + sha256), NEVER the body itself (it may
    # quote anything, including secret-looking content). audit_emit is
    # best-effort and can never raise into this send path.
    meta = {"len": len(body), "sha256": sha256_hex(body)}
    try:
        proc = subprocess.run(
            ["osascript", "-e", _SEND_TEXT, body, target],
            capture_output=True, text=True, timeout=SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        detail = (
            f"osascript did not return within {SEND_TIMEOUT_S}s. Messages is "
            "wedged, so nothing was delivered"
        )
        _log.error("send_text hung: %s", detail)
        audit_emit(actor="daemon", action="imessage.send_text", target=target,
                   args={**meta, "error": "TimeoutExpired",
                         "timeout_s": SEND_TIMEOUT_S},
                   result=SEND_HUNG)
        return SendResult(SEND_HUNG, detail)
    except Exception as e:  # OSError and friends: audit, then re-raise unchanged
        audit_emit(actor="daemon", action="imessage.send_text", target=target,
                   args={**meta, "error": type(e).__name__}, result=SEND_FAILED)
        raise
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        _log.error("send_text failed: %s", stderr)
        audit_emit(actor="daemon", action="imessage.send_text", target=target,
                   args={**meta, "stderr": stderr[:120]},
                   result=SEND_FAILED)
        return SendResult(SEND_FAILED, f"osascript rc={proc.returncode}: {stderr[:160]}")
    audit_emit(actor="daemon", action="imessage.send_text", target=target,
               args=meta, result=SEND_OK)
    return SendResult(SEND_OK)


def send_text(target: str, body: str, *, marker: bool = True) -> bool:
    """True when the message went out, False when it did not.

    Kept as the bool front door for existing callers. The one behaviour change
    is that a wedged Messages now returns False instead of raising
    `subprocess.TimeoutExpired`; callers that need to know a wedge from an
    ordinary failure call `send_text_result` instead.
    """
    return send_text_result(target, body, marker=marker).ok


_SEND_CHAT = '''
on run argv
  set theText to item 1 of argv
  set theTarget to item 2 of argv
  tell application "Messages"
    send theText to chat id theTarget
  end tell
end run
'''


def send_chat_text(chat_target: str, body: str) -> bool:
    """Send text to a GROUP chat by chat id.

    `send_text` addresses a `participant`, which is a one-to-one buddy and
    cannot name a group. Group replies therefore need `chat id`. The ⚡ marker
    is kept: it is how the poller recognizes its own club messages coming back
    (loop prevention, and the anchor for inline-reply addressing).
    """
    if body and not looks_like_own_reply(body):
        body = f"{REPLY_MARKER} {body}"
    meta = {"len": len(body), "sha256": sha256_hex(body)}
    try:
        proc = subprocess.run(
            ["osascript", "-e", _SEND_CHAT, body, chat_target],
            capture_output=True, text=True, timeout=30,
        )
    except Exception as e:  # timeout / OSError — audit, then re-raise unchanged
        audit_emit(actor="daemon", action="imessage.send_chat_text",
                   target=chat_target, args={**meta, "error": type(e).__name__},
                   result="failed")
        raise
    if proc.returncode != 0:
        _log.error("send_chat_text failed: %s", proc.stderr.strip())
        audit_emit(actor="daemon", action="imessage.send_chat_text",
                   target=chat_target,
                   args={**meta, "stderr": (proc.stderr or "").strip()[:120]},
                   result="failed")
        return False
    audit_emit(actor="daemon", action="imessage.send_chat_text",
               target=chat_target, args=meta, result="ok")
    return True


def send_file(target: str, path: str) -> bool:
    # Outbound files are privileged too: audit basename only (paths can embed
    # anything), never the file content.
    meta = {"file": Path(str(path)).name}
    try:
        proc = subprocess.run(
            ["osascript", "-e", _SEND_FILE, str(path), target],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as e:  # timeout / OSError — audit, then re-raise unchanged
        audit_emit(actor="daemon", action="imessage.send_file", target=target,
                   args={**meta, "error": type(e).__name__}, result="failed")
        raise
    if proc.returncode != 0:
        _log.error("send_file failed: %s", proc.stderr.strip())
        audit_emit(actor="daemon", action="imessage.send_file", target=target,
                   args={**meta, "stderr": (proc.stderr or "").strip()[:120]},
                   result="failed")
        return False
    audit_emit(actor="daemon", action="imessage.send_file", target=target,
               args=meta, result="ok")
    return True


# ------------------------------------------------- Apple Events health probe
#
# Verified live on 2026-08-04 while Messages was wedged: `get name` of the
# Messages application returned INSTANTLY, so it is worthless as a probe. What
# hung was every form of service access: `count services`, `get id of 1st
# service`, `get id of every service`, and the `whose service type = iMessage`
# filter. The probe below therefore does the one thing that actually stalls,
# which is also the exact first statement of _SEND_TEXT, and it sends nothing.

PROBE_PASS = "pass"
PROBE_FAIL = "fail"
PROBE_UNKNOWN = "unknown"

# Much shorter than SEND_TIMEOUT_S. A healthy service query answers in well
# under a second; anything past a few seconds is the wedge, not slowness.
PROBE_TIMEOUT_S = 10.0

_PROBE_SERVICE = '''
tell application "Messages"
  get id of 1st service whose service type = iMessage
end tell
'''


@dataclass(frozen=True)
class ProbeResult:
    """pass / fail / unknown, and never anything else.

    `unknown` means the probe could not reach a verdict. It is truthy-FALSE on
    purpose: `if not probe:` treats an unknown exactly like a failure, so an
    unknown can never be silently read as healthy.
    """

    status: str            # PROBE_PASS | PROBE_FAIL | PROBE_UNKNOWN
    detail: str = ""
    hung: bool = False     # the probe itself timed out (the wedge signature)

    @property
    def passed(self) -> bool:
        return self.status == PROBE_PASS

    def __bool__(self) -> bool:
        return self.passed

    def __str__(self) -> str:
        return f"{self.status}: {self.detail}" if self.detail else self.status


def probe_send_path(*, timeout: float = PROBE_TIMEOUT_S) -> ProbeResult:
    """Is the Apple Events path into Messages healthy? Sends nothing.

    Bounded by `timeout`, so a wedged Messages costs that many seconds instead
    of blocking the caller forever. A timeout is reported as a FAIL carrying
    hung=True, because a service query that never returns is the confirmed
    signature of the wedge and not an inconclusive result.

    Messages.app must already be running: `tell application "Messages"` LAUNCHES
    it, and a monitor must not start a GUI app as a side effect of looking. Not
    running is reported as `unknown` rather than guessed either way; pair this
    probe with a plain `pgrep -x Messages` liveness check.

    Where to run it: as a LaunchAgent on the machine that owns Messages. Apple
    Events carry a per-client TCC grant, and whether an ssh session's context
    matches launchd's is UNVERIFIED, so an ssh run that comes back rc!=0 may be
    a grant difference rather than a real break. A hang is the more portable
    signal in principle, because a blocked Apple Event does not depend on which
    client asked. One ssh run on the Studio on 2026-08-05 is recorded as having
    blocked past its bound while `get name` answered immediately. Treat that as
    UNVERIFIED: it is a single observation, the bound it blew is written down as
    12s in this repo and 15s in scripts/studio_watch.md, and it has not been
    reproduced under launchd.
    """
    try:
        r = subprocess.run(
            ["/usr/bin/pgrep", "-x", "Messages"],
            capture_output=True, text=True, timeout=5,
        )
        running = r.returncode == 0
    except Exception as e:  # noqa: BLE001: a probe must never raise at its caller
        return ProbeResult(
            PROBE_UNKNOWN,
            f"could not tell whether Messages is running: {type(e).__name__}",
        )
    if not running:
        return ProbeResult(
            PROBE_UNKNOWN,
            "Messages.app is not running, and probing would launch it",
        )
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", _PROBE_SERVICE],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return ProbeResult(
            PROBE_FAIL,
            f"iMessage service query did not return within {timeout:.0f}s. "
            "The Apple Events path is wedged and every send will hang",
            hung=True,
        )
    except Exception as e:  # noqa: BLE001
        return ProbeResult(
            PROBE_UNKNOWN, f"could not run osascript: {type(e).__name__}: {e}"
        )
    if proc.returncode != 0:
        return ProbeResult(
            PROBE_FAIL,
            f"osascript rc={proc.returncode}: {(proc.stderr or '').strip()[:160]}",
        )
    ident = (proc.stdout or "").strip()
    if not ident:
        return ProbeResult(PROBE_FAIL, "iMessage service query returned no id")
    return ProbeResult(PROBE_PASS, f"iMessage service reachable (id {ident[:60]})")


# ------------------------------------------------------------ async transport


class IMessageTransport:
    """Polls chat.db and feeds the dispatcher; never blocks the loop."""

    def __init__(self, cfg: Config, dispatcher, tasks, club_handler=None):
        self.cfg = cfg
        self.dispatcher = dispatcher
        self.tasks = tasks
        # Club/board group chat: its rows go HERE and never to the dispatcher.
        # `club_handler` is an async callable (row, send) -> None, wired in
        # main.py from ymir.plugins.clubroom.group_hooks. Left None (nothing
        # wired), club rows are consumed and IGNORED — the fail-safe direction:
        # a configured club chat can never fall through to the router.
        self._club_chats = frozenset(club_chat_ids(cfg))
        self._club_target = club_send_target(cfg)
        self._club_handler = club_handler
        self._conn: sqlite3.Connection | None = None
        self._state = self._load_state()
        # Replay guard (see run()): set mirror of state["seen_guids"] for O(1)
        # membership checks; the list itself lives in _state so it serializes
        # with the rest of the state and keeps FIFO order for the cap.
        self._seen_guids: set[str] = set(self._state.get("seen_guids") or [])
        # Guids the FIFO evicted during the CURRENT poll batch. Without this,
        # a replay batch larger than the cap phase-locks with eviction: the
        # first miss re-records its guid, which evicts the guid exactly
        # SEEN_GUIDS_CAP positions ahead in the same batch, so that row
        # misses too — every row of the re-sync dispatches again. Consulting
        # this set alongside _seen_guids makes the guard immune to evictions
        # it caused itself within a batch. Cleared per fetch, so it is
        # bounded by batch size and never persisted.
        self._batch_evicted: set[str] = set()
        # Basenames of files Ymir has recently SENT. Text replies carry the ⚡
        # marker so they're filtered by looks_like_own_reply, but attachment-only
        # replies (voice notes, generated media) have no text to mark — without
        # this they come back as is_from_me rows and get re-ingested as new
        # requests (self-mode feedback loop / quota drain). Bounded + in-memory.
        self._sent_attachments: deque[str] = deque(maxlen=64)
        # Text echo guard. In self mode Ymir sends AS the owner, so its own
        # replies come back with is_from_me=1 and are indistinguishable from
        # something he typed. The only previous defence was a leading-glyph
        # check, and measured against the real reply corpus it caught 4 of 92:
        # 96% of Ymir's own output was eligible to be re-ingested as a fresh
        # request, routed, and answered, which is what produced dispatches on
        # days the owner sent nothing. Hashes, not text: this lives in memory
        # for as long as the daemon runs and does not need to hold his words.
        self._sent_texts: deque[str] = deque(maxlen=256)
        # Poll-failure backoff. Error paths (connect failure, sqlite error,
        # unexpected exception) used to retry at a FIXED poll_seconds — a
        # revoked-FDA / locked chat.db was hammered every 2s forever. Now the
        # error sleep escalates on the Fibonacci curve (2, 2, 4, 6, 10, ... s)
        # capped at 60s, and one successful poll iteration resets it. The
        # HEALTHY path still sleeps exactly poll_seconds — backoff only ever
        # touches failure timing.
        base = max(0.001, float(cfg.imessage.poll_seconds))
        self._backoff = Backoff(base=base, cap=max(60.0, base))

    def _load_state(self) -> dict:
        """LOUD state load. A corrupt imessage.state.json used to be silently
        swallowed, and run() would then treat the missing last_seen_rowid as
        first boot and jump to the tip — discarding every message received
        while Ymir was down, with no trace. Now corruption is quarantined
        (imessage.state.json.corrupt-<n>), logged at ERROR, recorded as an
        integrity event, and flagged so run() can announce the gap."""
        self._state_corrupt = False
        loaded, status = load_json_state(STATE, expect=dict, label="imessage")
        if status in ("corrupt", "unreadable"):
            self._state_corrupt = True
            return {}
        if status != "ok":
            return {}
        rowid = loaded.get("last_seen_rowid")
        if rowid is not None and (
            isinstance(rowid, bool) or not isinstance(rowid, int) or rowid < 0
        ):
            kept = quarantine_file(STATE)
            _log.error(
                "imessage state: last_seen_rowid is invalid (%r) — treating "
                "the file as corrupt (preserved as %s)",
                rowid, kept or "(rename failed)",
            )
            self._state_corrupt = True
            return {}
        # Replay-guard memory: guids of messages already consumed. A legacy
        # state file predates the key — treat as empty. A wrong shape is
        # dropped rather than quarantined: losing the guard only re-exposes
        # the rowid cursor's iCloud-resync blind spot for one window, which
        # is not worth discarding a valid cursor over.
        guids = loaded.get("seen_guids", [])
        if not isinstance(guids, list):
            _log.warning(
                "imessage state: seen_guids has invalid shape (%s) — resetting",
                type(guids).__name__,
            )
            guids = []
        kept_guids = [g for g in guids if isinstance(g, str) and g]
        if len(kept_guids) != len(guids):
            _log.warning(
                "imessage state: dropped %d non-string seen_guids entries",
                len(guids) - len(kept_guids),
            )
        # Dedupe (order-preserving, first occurrence wins) BEFORE the cap
        # slice: a duplicated guid in a tampered/merged file would break the
        # list/set lockstep on eviction — pop(0) removes the set entry while
        # the second list copy lingers, failing the guard open for that guid
        # — and duplicates silently shrink effective capacity.
        deduped = list(dict.fromkeys(kept_guids))
        if len(deduped) != len(kept_guids):
            _log.warning(
                "imessage state: dropped %d duplicate seen_guids entries",
                len(kept_guids) - len(deduped),
            )
        loaded["seen_guids"] = deduped[-SEEN_GUIDS_CAP:]
        return loaded

    def _save_state(self) -> None:
        """Atomically persist last-seen state (temp+replace). A torn write here
        would corrupt last_seen_rowid and silently drop every message received
        during downtime — or replay a flood — so it must never be partial."""
        try:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(
                dir=str(STATE.parent), prefix=".imessage.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self._state, f)
                os.replace(tmp, str(STATE))
            finally:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
        except OSError as e:
            _log.warning("imessage state persist failed: %s", e)

    def _record_seen_guid(self, guid) -> None:
        """Remember a consumed row's guid for the replay guard. Bounded FIFO:
        past SEEN_GUIDS_CAP the oldest guid is forgotten (list and set stay in
        lockstep, so membership never drifts). Evicted guids are noted in
        _batch_evicted so the replay check stays immune to evictions the
        current batch itself caused. Caller persists via _save_state."""
        if not isinstance(guid, str) or not guid or guid in self._seen_guids:
            return
        self._seen_guids.add(guid)
        seen = self._state.setdefault("seen_guids", [])
        seen.append(guid)
        while len(seen) > SEEN_GUIDS_CAP:
            evicted = seen.pop(0)
            self._seen_guids.discard(evicted)
            self._batch_evicted.add(evicted)

    def _note_sent_attachment(self, path: str) -> None:
        try:
            self._sent_attachments.append(Path(str(path)).name)
        except (TypeError, ValueError):
            pass

    @staticmethod
    def _text_key(text: str | None) -> str:
        """Whitespace-insensitive fingerprint of a message body.

        iMessage preserves the body verbatim, but a reply is assembled from
        pieces and can pick up incidental leading or trailing space on the way
        out, so the comparison collapses runs of whitespace before hashing.
        """
        return sha256_hex(" ".join((text or "").split()))

    def _note_sent_text(self, text: str | None) -> None:
        key = self._text_key(text)
        if key:
            self._sent_texts.append(key)

    def _forget_sent_text(self, text: str | None) -> None:
        """Undo a note after a failed send, so a message that never reached the
        chat cannot swallow the owner typing those same words later."""
        try:
            self._sent_texts.remove(self._text_key(text))
        except ValueError:
            pass

    def _is_echoed_text(self, row: dict) -> bool:
        """True when a row is text Ymir itself just sent, coming back around.

        CONSUMES the marker on a match. If the owner later types the same words
        himself they must route normally, so one send may swallow exactly one
        echo and no more. That asymmetry is deliberate: silently eating his
        input is a worse failure than answering one duplicate.
        """
        if self.cfg.imessage.mode != "self" or not row.get("is_from_me"):
            return False
        body = (row.get("text") or "").strip()
        if not body:
            return False
        key = self._text_key(body)
        try:
            self._sent_texts.remove(key)
        except ValueError:
            return False
        return True

    def _is_echoed_attachment(self, row: dict) -> bool:
        """True when a row is a file Ymir itself just sent coming back around: in
        self mode, an is_from_me row with attachments and no real text whose
        every attachment matches a recently-sent basename. Those must be skipped
        so Ymir doesn't answer its own outgoing files."""
        if self.cfg.imessage.mode != "self" or not row.get("is_from_me"):
            return False
        if (row.get("text") or "").strip():
            return False
        atts = row.get("attachments") or []
        if not atts:
            return False
        recent = set(self._sent_attachments)
        return all(Path(str(a)).name in recent for a in atts)

    async def _ensure_conn(self) -> bool:
        """Ensure a live chat.db connection, (re)connecting if needed. Returns
        False (logged) instead of raising, so neither a boot-time FDA/lock issue
        nor a stale handle can crash the transport and take the daemon down."""
        if self._conn is not None:
            return True
        try:
            self._conn = await self.tasks.run_sync(db_connect)
            return True
        except Exception as e:  # noqa: BLE001 — connect must not crash the loop
            _log.warning("chat.db connect failed (will retry): %s", e)
            return False

    def _sender_for(self, chat_id: str) -> str:
        # In self mode we always reply to our own chat identifier.
        return self.cfg.imessage.chat_identifier or chat_id

    def make_club_send(self):
        """Text-only send closure bound to the club group chat. Deliberately
        not `make_send`: that resolves through `_sender_for`, which in self
        mode rewrites every target to the OWNER's chat — a club reply would
        land in Alikhan's self-chat instead of the room. No files, no voice."""
        target = self._club_target

        async def send(text: str) -> None:
            if not target or not text:
                return
            await self.tasks.run_sync(send_chat_text, target, str(text))

        return send

    def make_send(self, chat_id: str):
        """Async send closure for the dispatcher."""
        target = self._sender_for(chat_id)

        async def send(reply: Reply) -> None:
            # Voice output: synthesize the text and send it as an audio file.
            # voice_only suppresses the text bubble; otherwise text is sent too.
            spoke = False
            if reply.voice and reply.text and self.cfg.voice.enabled:
                audio = await self.tasks.run_sync(
                    voice.synthesize, reply.text, self.cfg.voice
                )
                if audio:
                    self._note_sent_attachment(audio)
                    spoke = await self.tasks.run_sync(send_file, target, audio)
            if reply.text and not (spoke and reply.voice_only):
                # Noted BEFORE the send, not after: the poll loop runs
                # concurrently and can see the row land before an
                # after-the-fact note would have been recorded, which is
                # exactly the race that lets Ymir answer itself. Unwound
                # below if the send never happened.
                self._note_sent_text(reply.text)
                sent = await self.tasks.run_sync(send_text, target, reply.text)
                if not sent:
                    self._forget_sent_text(reply.text)
                    raise RuntimeError("iMessage text send failed")
            for f in reply.files:
                self._note_sent_attachment(f)
                sent = await self.tasks.run_sync(send_file, target, f)
                if not sent:
                    raise RuntimeError("iMessage file send failed")

        return send

    async def _maybe_transcribe(self, row: dict) -> None:
        """If a row is an audio voice note with no text, transcribe it.

        On success, sets row["text"] to the transcript, marks row["voice_in"],
        and drops the audio file from row["attachments"] so it isn't re-sent
        or re-read downstream. Never raises; degrades to no-op if disabled or
        no whisper tool is installed.
        """
        vcfg = self.cfg.voice
        if not (vcfg.enabled and vcfg.transcribe_in):
            return
        if (row.get("text") or "").strip():
            return
        audio = [a for a in row.get("attachments", []) if voice.is_audio(a)]
        if not audio:
            return
        text = await self.tasks.run_sync(voice.transcribe, audio[0], vcfg)
        if text:
            row["text"] = text
            row["voice_in"] = True
            row["attachments"] = [
                a for a in row.get("attachments", []) if a != audio[0]
            ]

    async def run(self) -> None:
        # Connect with retries — a transient FDA revoke or chat.db lock at boot
        # must not crash the transport (which would take the daemon down).
        # Fibonacci backoff (capped): a persistent failure stops hammering the
        # DB every poll_seconds; the first success resets the curve.
        while not await self._ensure_conn():
            await asyncio.sleep(self._backoff.next())
        self._backoff.reset()
        if "last_seen_rowid" not in self._state:
            if getattr(self, "_state_corrupt", False):
                # Not a real first boot: the state file was corrupt. Starting
                # from the tip is still the safe choice (replaying an unknown
                # window risks a flood / quota drain), but say so LOUDLY —
                # messages received while Ymir was down were NOT processed.
                _log.error(
                    "imessage state was corrupt — starting from the current "
                    "tip. Messages received while Ymir was down were NOT "
                    "processed; recover them manually from the preserved "
                    "imessage.state.json.corrupt-<n> file if needed."
                )
            # first boot: start at the tip, don't replay history
            try:
                self._state["last_seen_rowid"] = await self.tasks.run_sync(
                    max_rowid, self._conn
                )
            except Exception:  # noqa: BLE001
                _log.exception("could not read max rowid; starting from tip=0")
                self._state["last_seen_rowid"] = 0
            self._save_state()
        _log.info("polling %s", log.kv(
            mode=self.cfg.imessage.mode,
            chat=self.cfg.imessage.chat_identifier or "(handles)",
            from_rowid=self._state["last_seen_rowid"],
        ))
        while True:
            try:
                if not await self._ensure_conn():
                    # reconnect failed — escalate instead of a fixed-interval
                    # hammer (Fibonacci, capped; reset by the next good poll)
                    await asyncio.sleep(self._backoff.next())
                    continue
                rows = await self.tasks.run_sync(
                    fetch_new, self._conn, self.cfg, self._state["last_seen_rowid"]
                )
                # Fresh batch: forget the previous batch's evictions. The
                # immunity window (see _batch_evicted in __init__) is
                # per-batch by design — a re-sync arrives as one fetch — and
                # clearing here keeps the set bounded by batch size.
                self._batch_evicted.clear()
                for row in rows:
                    # Advance + persist the rowid per row in a finally, so one
                    # row failing neither replays earlier rows on restart nor
                    # loops forever on a poison message (at-most-once delivery).
                    try:
                        # Replay guard: an iCloud re-sync re-INSERTs old
                        # messages at fresh ROWIDs, so the cursor sees them as
                        # new input. Each copy carries the original message's
                        # guid — skip anything already consumed, INCLUDING
                        # guids the FIFO evicted earlier in this same batch
                        # (recording one missed row must never push a later
                        # row of the batch out of the guard). The finally
                        # still advances the cursor past the replayed row.
                        guid = row.get("guid")
                        if isinstance(guid, str) and (
                            guid in self._seen_guids or guid in self._batch_evicted
                        ):
                            _log.info(
                                "replay guard: skipping re-synced message %s",
                                log.kv(rowid=row.get("rowid"), guid=guid),
                            )
                            continue
                        # Club group chat: its own mini-dispatcher, never the
                        # router and never memory.db. Placed after the replay
                        # guard (so a re-sync cannot double-reply) and before
                        # everything else — no transcription of a board
                        # member's voice note, no is_request gate, no
                        # dispatcher. The `finally` below still records the
                        # guid and advances the cursor, exactly as for any
                        # other consumed row.
                        if (row.get("chat_identifier") or "") in self._club_chats:
                            if self._club_handler is not None:
                                await self._club_handler(row, self.make_club_send())
                            continue
                        await self._maybe_transcribe(row)
                        if (
                            is_request(row, self.cfg)
                            and not self._is_echoed_attachment(row)
                            and not self._is_echoed_text(row)
                        ):
                            meta: dict = {}
                            if row.get("voice_in"):
                                meta["voice_in"] = True
                            msg = Message(
                                chat_id=row["chat_identifier"] or "imessage",
                                text=row["text"] or "",
                                source="imessage",
                                attachments=row["attachments"],
                                meta=meta,
                            )
                            await self.dispatcher.handle(msg, self.make_send(msg.chat_id))
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 — one bad row must not sink the batch
                        _log.exception("handling imessage rowid=%s failed", row.get("rowid"))
                    finally:
                        # Record EVERY consumed row's guid — handled, filtered,
                        # replayed, and poison rows alike — so a later re-sync
                        # of the same message can never look new again.
                        self._record_seen_guid(row.get("guid"))
                        self._state["last_seen_rowid"] = row["rowid"]
                        # Persist OFF the loop: the payload now carries up to
                        # SEEN_GUIDS_CAP guids (~tens of KB), and hundreds of
                        # back-to-back synchronous temp+replace writes during
                        # a big re-sync would stall every other task. Awaiting
                        # here preserves the crash-consistency contract: rows
                        # are handled strictly sequentially, last_seen_rowid
                        # and seen_guids advance together in one atomic write,
                        # and a crash between rows leaves the persisted pair
                        # consistent as of the last completed row.
                        await self.tasks.run_sync(self._save_state)
            except asyncio.CancelledError:
                raise
            except sqlite3.Error as e:
                # DB-level error (stale handle, chat.db rewritten/locked) — drop
                # the connection so the next iteration reconnects instead of
                # spinning on a dead handle.
                _log.warning("chat.db error, will reconnect: %s", e)
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                await asyncio.sleep(self._backoff.next())
                continue
            except Exception:  # noqa: BLE001 — poll loop must survive
                _log.exception("poll iteration failed")
                await asyncio.sleep(self._backoff.next())
                continue
            # Healthy iteration: forgive the backoff and keep the exact
            # configured cadence — escalation is for failures only.
            self._backoff.reset()
            await asyncio.sleep(self.cfg.imessage.poll_seconds)
