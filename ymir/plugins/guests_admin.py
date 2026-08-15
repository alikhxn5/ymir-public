"""guests_admin — the OWNER's window into the guest chatbox.

The guest transport (`ymir/transports/guestweb.py`) has run a real chat surface
for real people for weeks, and until now nothing outside that transport ever
read what it writes. The owner asked to be able to "call onto it"; there was no
code that could. This plugin is that surface, and only that: three read-only
views over the files the transport already keeps.

  "guests"                  every configured guest: name, tier, enabled state,
                            message count, last activity, consent, brief state
  "guests read wilma"    that guest's recent turns, newest last, capped,
                            with an "N older" marker for what was left out
  "guests stats"            today's usage against the daily/global caps, who is
                            near one, and the all-time totals

WHAT THIS IS, AND IS NOT
------------------------
It is DISCLOSED reading. The consent copy every guest accepts before their
first message says the owner can read these conversations; the transcript is
kept for that reason and the guest is told so. This plugin does not widen what
is stored, does not store anything new, and adds no capability the guests were
not told about. It is the owner reading his own machine's records.

It is NOT a way in. Nothing here writes, deletes or edits: erasure stays with
the guest's own /gapi/forget route and with the owner's hands on the files.
There is no path from a guest message to this code — the guest transport is
constructed with (cfg, brain, tasks) only and holds no dispatcher, so a guest
cannot route to any plugin at all — and this module refuses a message that did
not arrive on one of the owner's own transports anyway (`OWNER_SOURCES`, the
same shape `plugins/device.py` uses).

ZERO BRAIN CALLS. Pure stdlib file reads: no `ctx.brain`, no agent, no tool
loop, no Max-quota spend, so the capability manifest entry is `(REPLY_CHANNEL,)`
— the floor — and the class re-declares it (a self-declaration can only narrow).

WHAT IT READS (all written by the transport; all excluded from iCloud sync)
--------------------------------------------------------------------------
  DATA/guests/<gid>.json          transcript  {"guest_id", "turns":[{role,text,ts}]}
  DATA/guests/<gid>_brief.json    per-guest brief preferences (guestbrief)
  DATA/guests_consent.json        {"version", "entries":[{guest_id, terms_version, …}]}
  DATA/guests_usage.json          {"date", "per_guest", "total", "attempts", …}

The roster (who exists, their display name, tier, enabled flag, brief flag) is
read from the CONFIG SNAPSHOT the daemon loaded at boot (`ctx.extras["guests"]`).
The transport re-reads config.json per request so a revocation lands instantly;
this plugin deliberately does not open config.json at all — it neither writes
nor parses the file that holds the invite tokens, and it never prints a token.
A roster edit therefore shows up here after the next restart, which is the
honest tradeoff for not touching that file.

FLAT-NAMESPACE SAFETY
---------------------
`DATA/guests/` is a flat directory shared by transcripts and `_brief` files, so
a guest id is a FILENAME. `_ID_RE` and `RESERVED_ID_SUFFIXES` below are copied
verbatim from the transport and pinned to it by `tests/test_guests_admin.py`;
nothing that fails them is ever turned into a path. Guest names typed by the
owner are resolved against the KNOWN id set (roster + validated files already on
disk) rather than being interpolated into a path, so "read ../../config" cannot
name a file even before the id check refuses it.

Every reader is total: a missing store, a half-written file, a garbage document
or an unknown name each produce a plain sentence, never a traceback.

THE READ VIEW IS EPHEMERAL
--------------------------
`Dispatcher._invoke` stores every plugin reply in the owner's memory.db, so a
"guests read" reply would copy those turns into the owner's own history — the
one place the transport deliberately keeps guest text OUT of, because `facts`
mines recent conversation and the nightly rollups summarize it. Left alone,
the owner's long-term memory would slowly fill with his friends' private
messages and then carry them into his system prompts.

So the read reply sets `Reply.ephemeral`, and the dispatcher writes
`router.EPHEMERAL_PLACEHOLDER` to memory.db instead of the text. The owner sees
the excerpt; memory keeps only the fact that he looked. The whole read path
carries the flag, including the "no turns yet" and "will not parse" answers,
so the flag belongs to the PATH and not to a judgement about which sentence
happens to quote someone.

`guests` and `guests stats` deliberately do NOT set it. Neither renders a
single word a guest wrote: they carry display names, counts and cap numbers,
all of which come from the owner's own config roster and his own machine's
tallies. Those are his records about his own setup, they are the kind of thing
a follow-up question needs in context ("what about Cody"), and dropping them
from memory would cost real continuity to protect nothing the guest said.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from .. import log
from ..capabilities import REPLY_CHANNEL
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.guests_admin")

#: Where the guest stores live. A module global (not a captured constant) so
#: tests can redirect it without touching the live DATA directory.
DATA_DIR = DATA

# --------------------------------------------------------------------------- #
# copied from ymir/transports/guestweb.py — pinned by tests/test_guests_admin.py
# --------------------------------------------------------------------------- #
# The transport must not import plugins (that isolation is load-bearing and
# tests/test_guestweb.py asserts it), and this plugin must not import the
# transport (it would drag FastAPI into plugin discovery). So the two agree by
# convention, and the tests refuse to let the convention drift: identical id
# validation, identical reserved suffixes, identical cap defaults.

#: Guest ids become file names under DATA/guests/. Validate exactly as hard as
#: the transport does — never more loosely.
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
#: An id ending in one of these would alias another guest's `_brief` file.
RESERVED_ID_SUFFIXES = ("_brief",)
#: Cap defaults, used when the roster does not set them.
DEFAULT_DAILY_CAP = 30
DEFAULT_GLOBAL_CAP = 120

# --------------------------------------------------------------------------- #
# this plugin's own limits
# --------------------------------------------------------------------------- #

#: Transports a message may arrive on and still be the owner's. Anything else
#: (a synthetic message, an agent-derived one, some future guest-side path) is
#: refused before a single file is opened. Mirrors `plugins/device.py`.
OWNER_SOURCES = frozenset({"imessage", "web"})

DEFAULT_TURNS = 20          # turns shown by "guests read <name>"
MAX_TURNS_SHOWN = 100       # hard ceiling, whatever the owner asks for
TURN_CHARS = 400            # per-turn truncation in the rendered view
MAX_ORPHANS = 20            # stale on-disk transcripts listed at most
NEAR_CAP = 0.8              # "near a cap" threshold, as a fraction of it
DAY = 86400


# --------------------------------------------------------------------------- #
# paths + total readers
# --------------------------------------------------------------------------- #

def _guests_dir() -> Path:
    return Path(DATA_DIR) / "guests"


def _consent_path() -> Path:
    return Path(DATA_DIR) / "guests_consent.json"


def _usage_path() -> Path:
    return Path(DATA_DIR) / "guests_usage.json"


def valid_gid(gid: Any) -> bool:
    """Exactly the transport's rule: a lowercase id that cannot traverse or
    alias anything in the flat DATA/guests/ namespace."""
    text = str(gid or "")
    if not _ID_RE.fullmatch(text):
        return False
    return not text.endswith(RESERVED_ID_SUFFIXES)


def _transcript_path(gid: str) -> Path:
    """Path to a guest's transcript. Callers MUST have passed `valid_gid`."""
    if not valid_gid(gid):
        raise ValueError("invalid guest id")
    return _guests_dir() / f"{gid}.json"


def _brief_path(gid: str) -> Path:
    """Path to a guest's brief preferences (guestbrief writes this name)."""
    if not valid_gid(gid):
        raise ValueError("invalid guest id")
    return _guests_dir() / f"{gid}_brief.json"


def _read_json(path: Path) -> tuple[Any, str]:
    """(document, state) where state is "ok" | "missing" | "corrupt".

    Never raises. A file that exists but will not parse is CORRUPT and says so
    — the owner needs to know the difference between "nobody has written yet"
    and "the store is damaged"."""
    try:
        raw = Path(path).read_text()
    except FileNotFoundError:
        return None, "missing"
    except OSError as e:  # unreadable, a directory, a permissions problem
        _log.warning("guest store unreadable %s", log.kv(err=type(e).__name__))
        return None, "corrupt"
    try:
        return json.loads(raw), "ok"
    except ValueError:
        return None, "corrupt"


def _load_transcript(gid: str) -> dict:
    """{"turns": [...], "state": ...} for one guest. Total.

    Mirrors the transport's own filtering: only user/assistant rows with a
    numeric timestamp survive, so a hand-edited or half-written file degrades
    to the turns it can still prove rather than to an exception."""
    if not valid_gid(gid):
        return {"turns": [], "state": "invalid"}
    doc, state = _read_json(_transcript_path(gid))
    turns: list[dict] = []
    rows = doc.get("turns") if isinstance(doc, dict) else None
    for t in rows or []:
        if not isinstance(t, dict) or t.get("role") not in ("user", "assistant"):
            continue
        try:
            ts = float(t.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        turns.append({"role": t["role"], "text": str(t.get("text") or ""),
                      "ts": ts})
    if state == "ok" and not isinstance(doc, dict):
        state = "corrupt"
    return {"turns": turns, "state": state}


def _load_consent() -> tuple[list[dict], str]:
    doc, state = _read_json(_consent_path())
    entries = doc.get("entries") if isinstance(doc, dict) else None
    return [e for e in entries or [] if isinstance(e, dict)], state


def _load_usage() -> dict:
    """Today's usage, or an all-zero view when the file is stale/absent.

    Read-only: the transport owns the rollover. A file whose `date` is not
    today means nothing has been spent today, which is exactly what the owner
    should be shown."""
    doc, state = _read_json(_usage_path())
    today = time.strftime("%Y-%m-%d")
    blank = {"date": today, "per_guest": {}, "total": 0, "attempts": {},
             "attempts_total": 0, "briefs": {}, "commands": {},
             "state": state, "stale": False}
    if not isinstance(doc, dict):
        return blank
    if str(doc.get("date") or "") != today:
        blank["stale"] = True
        return blank

    def _int(v) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    def _counts(v) -> dict:
        return {str(k): _int(n) for k, n in v.items()} if isinstance(v, dict) else {}

    return {"date": today,
            "per_guest": _counts(doc.get("per_guest")),
            "total": _int(doc.get("total")),
            "attempts": _counts(doc.get("attempts")),
            "attempts_total": _int(doc.get("attempts_total")),
            "briefs": _counts(doc.get("briefs")),
            "commands": _counts(doc.get("commands")),
            "state": state, "stale": False}


#: guestbrief.FIELDS — the content preferences a guest may set. Duplicated
#: rather than imported (a plugin importing another plugin at discovery time is
#: an import-order hazard) and pinned to `guestbrief.FIELDS` by the tests.
BRIEF_FIELDS = ("topics", "regions", "city", "roles", "geo", "domain", "exclude")


def _brief_configured(gid: str) -> bool:
    """Has this guest actually set any brief preference yet? Total."""
    doc, _ = _read_json(_brief_path(gid)) if valid_gid(gid) else (None, "missing")
    if not isinstance(doc, dict):
        return False
    return any(k in doc for k in BRIEF_FIELDS)


# --------------------------------------------------------------------------- #
# the roster (config snapshot) → normalized people
# --------------------------------------------------------------------------- #

def _block(extras: Any) -> dict:
    """The `guests` config block from the boot snapshot. Total."""
    if not isinstance(extras, dict):
        return {}
    blk = extras.get("guests")
    return blk if isinstance(blk, dict) else {}


def _caps(block: dict) -> tuple[int, int]:
    """(per-guest daily cap, global daily cap) — the transport's own rule."""
    def _num(key: str, default: int) -> int:
        try:
            v = int(block.get(key, default))
        except (TypeError, ValueError):
            return default
        return v if v > 0 else default
    return (_num("daily_message_cap", DEFAULT_DAILY_CAP),
            _num("global_daily_cap", DEFAULT_GLOBAL_CAP))


def _people(block: dict) -> list[dict]:
    """Roster entries, normalized. Never raises, never returns a token.

    An entry whose id the TRANSPORT would refuse is kept and flagged rather
    than dropped: that person's link answers 404 and the owner is the only one
    who can fix it, so silence would be the worst outcome."""
    raw = block.get("people") if isinstance(block, dict) else None
    out: list[dict] = []
    seen: set[str] = set()
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            out.append({"id": "", "name": "(malformed entry)", "tier": "standard",
                        "enabled": False, "brief": False, "usable": False,
                        "problem": "roster entry is not an object"})
            continue
        gid = str(p.get("id") or "").strip()
        name = str(p.get("name") or gid).strip() or gid or "(unnamed)"
        usable = valid_gid(gid)
        problem = ""
        if not usable:
            problem = ("id is not usable as a file name, so this link 404s"
                       if gid else "roster entry has no id")
        elif gid in seen:
            problem = "duplicate id: two people would share one transcript"
        seen.add(gid)
        out.append({
            "id": gid,
            "name": name,
            "tier": "trusted" if p.get("tier") == "trusted" else "standard",
            "enabled": p.get("enabled") is True,
            "brief": p.get("brief") is True,
            "usable": usable,
            "problem": problem,
        })
    return out


# --------------------------------------------------------------------------- #
# the snapshot — one blocking pass over every store
# --------------------------------------------------------------------------- #

def snapshot(extras: Any) -> dict:
    """Everything the three views need. Blocking (file IO); total."""
    block = _block(extras)
    daily_cap, global_cap = _caps(block)
    usage = _load_usage()
    consent, consent_state = _load_consent()
    consented: dict[str, set] = {}
    for e in consent:
        gid = str(e.get("guest_id") or "")
        if gid:
            consented.setdefault(gid, set()).add(str(e.get("terms_version") or ""))

    guests: list[dict] = []
    known: set[str] = set()
    for person in _people(block):
        gid = person["id"]
        row = dict(person)
        row.update({"turns": 0, "msgs": 0, "last_ts": 0.0, "state": "missing",
                    "brief_set": False, "used_today": 0, "cap": daily_cap,
                    "consented": False, "terms": []})
        if person["usable"]:
            known.add(gid)
            doc = _load_transcript(gid)
            turns = doc["turns"]
            row["turns"] = len(turns)
            row["msgs"] = sum(1 for t in turns if t["role"] == "user")
            row["last_ts"] = max((t["ts"] for t in turns), default=0.0)
            row["state"] = doc["state"]
            row["brief_set"] = _brief_configured(gid)
            row["used_today"] = int(usage["per_guest"].get(gid, 0))
            row["consented"] = gid in consented
            row["terms"] = sorted(consented.get(gid, ()))
        row["near_cap"] = bool(daily_cap) and row["used_today"] >= daily_cap * NEAR_CAP
        guests.append(row)

    return {
        "enabled": block.get("enabled") is True,
        "configured": bool(block),
        "daily_cap": daily_cap,
        "global_cap": global_cap,
        "guests": guests,
        "orphans": _orphans(known),
        "usage": usage,
        "consent_rows": len(consent),
        "consent_state": consent_state,
        "terms_versions": sorted({str(e.get("terms_version") or "")
                                  for e in consent if e.get("terms_version")}),
    }


def _orphans(known: set) -> list[dict]:
    """Transcripts on disk with no roster entry — a revoked or renamed guest.

    Their data is still here and the owner is the only one who can decide what
    to do about it, so it is shown rather than hidden. Ids come from the
    DIRECTORY and are validated exactly like roster ids before use."""
    out: list[dict] = []
    try:
        names = sorted(p.name for p in _guests_dir().iterdir())
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        gid = name[: -len(".json")]
        if gid in known or not valid_gid(gid):
            continue
        doc = _load_transcript(gid)
        out.append({"id": gid, "turns": len(doc["turns"]),
                    "last_ts": max((t["ts"] for t in doc["turns"]), default=0.0),
                    "state": doc["state"]})
        if len(out) >= MAX_ORPHANS:
            break
    return out


# --------------------------------------------------------------------------- #
# resolution — a typed name becomes a KNOWN id, or nothing
# --------------------------------------------------------------------------- #

def resolve(target: str, snap: dict, strict: bool = True) -> tuple[dict | None, str]:
    """(guest row, error text). Case-insensitive over display name AND id.

    The candidate set is what the snapshot already found — roster entries and
    validated files on disk. A string that matches none of them never reaches a
    path, which is what makes traversal unrepresentable here rather than merely
    filtered.

    `strict=False` is the GUESS path: the owner wrote no read verb, so leftover
    words ("how are the guests doing") are a phrasing, not a name. A miss then
    returns no error text at all and the caller shows the listing, rather than
    scolding him about a guest called "doing". An ambiguous match still asks,
    because there he did name someone."""
    want = " ".join(str(target or "").split()).strip().casefold()
    if not want:
        return None, ("Which guest? Try \"guests\" for the list." if strict else "")
    rows = [g for g in snap.get("guests", []) if g.get("usable")]
    rows += [{"id": o["id"], "name": o["id"], "usable": True, "orphan": True,
              "tier": "standard", "enabled": False, "brief": False,
              "brief_set": False, "turns": o["turns"], "msgs": 0,
              "last_ts": o["last_ts"], "state": o["state"], "consented": False,
              "used_today": 0, "cap": snap.get("daily_cap", DEFAULT_DAILY_CAP),
              "terms": [], "near_cap": False, "problem": ""}
             for o in snap.get("orphans", [])]

    def _hits(pred) -> list[dict]:
        return [g for g in rows if pred(g)]

    exact = _hits(lambda g: want in (str(g["id"]).casefold(),
                                     str(g["name"]).casefold()))
    if len(exact) == 1:
        return exact[0], ""
    if len(exact) > 1:
        return None, _ambiguous(exact)
    first = _hits(lambda g: str(g["name"]).split()[:1] == [want]
                  if str(g["name"]).split() else False)
    if len(first) == 1:
        return first[0], ""
    if len(first) > 1:
        return None, _ambiguous(first)
    partial = _hits(lambda g: want in str(g["name"]).casefold()
                    or want in str(g["id"]).casefold())
    if len(partial) == 1:
        return partial[0], ""
    if len(partial) > 1:
        return None, _ambiguous(partial)
    if not strict:
        return None, ""
    names = ", ".join(str(g["name"]) for g in rows) or "none"
    return None, f"No guest called \"{target}\". I know: {names}."


def _ambiguous(rows: list[dict]) -> str:
    return ("That matches " + ", ".join(f"{g['name']} ({g['id']})" for g in rows)
            + ". Say the id.")


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #

def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _ago(ts: float, now: float) -> str:
    """Human "when", total over anything a hand-edited file can hold — a NaN,
    an infinity or a timestamp from the year 40000 all answer, none raise."""
    try:
        if not ts or ts != ts:                  # missing, or NaN
            return "never"
        delta = now - ts
        if delta < 90:                          # includes future stamps
            return "just now"
        if delta < 3600:
            return f"{int(delta // 60)}m ago"
        if delta < DAY:
            return f"{int(delta // 3600)}h ago"
        if delta < 14 * DAY:
            return f"{int(delta // DAY)}d ago"
        return time.strftime("%b %d", time.localtime(ts))
    except (ValueError, OSError, OverflowError, TypeError):
        return "unknown"


def _stamp(ts: float) -> str:
    if not ts:
        return "no timestamp"
    try:
        return time.strftime("%b %d %H:%M", time.localtime(ts))
    except (ValueError, OSError, OverflowError):
        return "no timestamp"


def _clip(text: str, limit: int = TURN_CHARS) -> str:
    """One turn, on one line, bounded. Newlines become slashes so a long guest
    message cannot fake the structure of the surrounding view."""
    flat = " / ".join(line.strip() for line in str(text or "").splitlines()
                      if line.strip())
    if len(flat) <= limit:
        return flat or "(empty)"
    return flat[:limit].rstrip() + "…"


def _state_note(state: str) -> str:
    if state == "corrupt":
        return "transcript file unreadable"
    if state == "invalid":
        return "id is not usable"
    return ""


def render_list(snap: dict, now: float | None = None) -> str:
    now = time.time() if now is None else now
    guests = snap.get("guests", [])
    orphans = snap.get("orphans", [])
    if not snap.get("configured"):
        return ("No guest chatbox is configured on this machine. The roster"
                " lives in the config.json \"guests\" block; nothing here"
                " reads or writes it.")
    if not guests and not orphans:
        return ("The guests block is configured but lists nobody. Add people to"
                " it in config.json and restart to see them here.")

    usage = snap.get("usage", {})
    head = (f"Guest chatbox: {'ON' if snap.get('enabled') else 'OFF'}."
            f" {len(guests)} configured,"
            f" {int(usage.get('total', 0))} of {snap.get('global_cap')} messages"
            " used today.")
    lines = [head]
    for g in guests:
        flags = [g["tier"], "enabled" if g["enabled"] else "DISABLED"]
        lines.append(f"\n{g['name']} ({g['id'] or 'no id'}) - {', '.join(flags)}")
        if not g["usable"]:
            lines.append(f"  {g['problem']}")
            continue
        if g["problem"]:
            lines.append(f"  {g['problem']}")
        note = _state_note(g["state"])
        if note:
            lines.append(f"  {note}")
        elif g["turns"]:
            lines.append(f"  {_plural(g['msgs'], 'msg')}"
                         f" / {_plural(g['turns'], 'turn')},"
                         f" last {_ago(g['last_ts'], now)}")
        else:
            lines.append("  no messages yet")
        brief = ("brief on, set up" if g["brief"] and g["brief_set"]
                 else "brief on, not set up yet" if g["brief"]
                 else "brief off")
        consent = ("consented" if g["consented"] else "no consent recorded")
        cap = f"{g['used_today']}/{g['cap']} today"
        if g["near_cap"]:
            cap += " (near the cap)"
        lines.append(f"  {consent}, {brief}, {cap}")

    if orphans:
        shown = ", ".join(f"{o['id']} ({_plural(o['turns'], 'turn')},"
                          f" last {_ago(o['last_ts'], now)})" for o in orphans)
        lines.append(f"\nOn disk with no roster entry: {shown}.")
    lines.append("\n\"guests read <name>\" for their recent turns,"
                 " \"guests stats\" for today's usage."
                 "\nRoster is the config as of the last restart; the chatbox"
                 " itself re-reads it live.")
    return "\n".join(lines)


def render_read(guest: dict, doc: dict, limit: int,
                now: float | None = None) -> str:
    now = time.time() if now is None else now
    name = guest.get("name") or guest.get("id")
    if doc.get("state") == "corrupt":
        return (f"{name}'s transcript file is on disk but will not parse."
                " Nothing was changed; the chatbox writes a fresh one on their"
                " next message.")
    turns = doc.get("turns") or []
    if not turns:
        if doc.get("state") == "missing":
            return (f"No conversation stored for {name} yet - they have not"
                    " sent a message.")
        return f"{name}'s transcript has no readable turns in it."

    shown = turns[-limit:] if limit > 0 else turns
    older = len(turns) - len(shown)
    head = (f"{name} ({guest.get('id')}), {_plural(len(turns), 'turn')} stored,"
            f" last activity {_ago(max(t['ts'] for t in turns), now)}.")
    lines = [head]
    if guest.get("orphan"):
        lines.append("No roster entry any more - their link is gone, the"
                     " transcript is not.")
    if older > 0:
        lines.append(f"...{older} older turn{'s' if older != 1 else ''} not shown.")
    who = str(name).split()[0] if str(name).split() else str(guest.get("id"))
    for t in shown:
        speaker = who if t["role"] == "user" else "Ymir"
        lines.append(f"[{_stamp(t['ts'])}] {speaker}: {_clip(t['text'])}")
    return "\n".join(lines)


def render_stats(snap: dict, now: float | None = None) -> str:
    now = time.time() if now is None else now
    usage = snap.get("usage", {})
    guests = [g for g in snap.get("guests", []) if g.get("usable")]
    total = int(usage.get("total", 0))
    gcap = int(snap.get("global_cap", DEFAULT_GLOBAL_CAP))
    lines = [f"Guest usage today ({usage.get('date')}):",
             f"  {total} of {gcap} global messages"]
    if gcap and total >= gcap * NEAR_CAP:
        lines[-1] += "  <- near the global cap"
    for g in sorted(guests, key=lambda x: -x["used_today"]):
        row = f"  {g['name']}: {g['used_today']} of {g['cap']}"
        if g["near_cap"]:
            row += "  <- near the cap"
        lines.append(row)
    if not guests:
        lines.append("  no usable guests configured")

    attempts = int(usage.get("attempts_total", 0))
    if attempts:
        lines.append(f"Attempts today: {attempts} (attempts never refund).")
    briefs = sum(int(v) for v in (usage.get("briefs") or {}).values())
    if briefs:
        lines.append(f"Briefs built today: {briefs}.")
    if usage.get("state") == "corrupt":
        lines.append("The usage file is unreadable, so today's counts may be"
                     " wrong. The transport rewrites it on the next message.")

    turns = sum(int(g["turns"]) for g in guests)
    turns += sum(int(o["turns"]) for o in snap.get("orphans", []))
    consented = sum(1 for g in guests if g["consented"])
    versions = snap.get("terms_versions", [])
    lines.append(
        f"All time: {_plural(len(guests), 'guest')},"
        f" {_plural(turns, 'stored turn')},"
        f" {_plural(snap.get('consent_rows', 0), 'consent row')}"
        f" across {_plural(len(versions), 'terms version')}.")
    missing = len(guests) - consented
    if missing > 0:
        lines.append(f"{missing} of them {'has' if missing == 1 else 'have'} not"
                     " accepted the terms yet, so they cannot send anything.")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# command parsing
# --------------------------------------------------------------------------- #

#: The longer form is tried FIRST: "guest chatbox status" must consume
#: "chatbox", or it would be read as a guest name.
_LEAD = re.compile(r"^\s*(?:ymir[,:\s]+)?(?:guest\s+chat\s?box|guests?)\b[\s:,-]*",
                   re.IGNORECASE)
_STATS_WORDS = ("stats", "usage", "quota", "quotas", "caps", "cap", "numbers")
_READ_WORDS = ("read", "show", "open", "log", "logs", "transcript", "transcripts",
               "chat", "chats", "conversation", "conversations", "history",
               "messages", "msgs")
_LIST_WORDS = ("", "list", "who", "roster", "all", "status", "people")
#: Matched against the ORIGINAL text, not its casefold: casefolding can change
#: a string's length ("ß" -> "ss"), and these offsets slice the original.
_COUNT_RE = re.compile(
    r"\b(?:last\s+)?(\d{1,4})\b(?:\s+(?:turns?|messages?|msgs?|lines?))?",
    re.IGNORECASE)
#: Words that are never a guest's name, stripped before what is left is
#: treated as one. Question shapes are here too ("who are my guests" must not
#: try to open a conversation with someone called "are").
_FILLER = ("with", "from", "for", "of", "the", "my", "me", "s", "please",
           "guest", "guests", "chatbox", "box", "conversation", "conversations",
           "chat", "chats", "log", "logs", "transcript", "transcripts",
           "history", "messages", "msgs", "turns", "last", "recent",
           "a", "an", "any", "are", "is", "was", "do", "does", "did", "i",
           "have", "has", "there", "how", "what", "many", "much", "on", "in",
           "up", "and", "to", "at", "it", "been", "today", "lately", "now")


def parse(text: str, params: dict | None = None) -> tuple[str, str, int]:
    """(mode, target, limit) — pure string work, no IO, never raises.

    mode is "list" | "read" | "guess" | "stats":
      * "read"  — the owner asked to read someone's conversation out loud
                  ("guests read wilma"), so a name that resolves to nobody
                  deserves to be told so;
      * "guess" — leftover words after "guests" with no read verb. Treated as a
                  name if one matches, and as a phrasing (show the listing) if
                  none does. This is what keeps "how are the guests doing" from
                  answering "no guest called doing".

    A count anywhere in the request caps the turns shown; `params` (the
    router's extraction) is only ever consulted for a NAME, never for a path
    and never for a mode."""
    raw = " ".join(str(text or "").split())
    body = _LEAD.sub("", raw, count=1).strip()
    limit = DEFAULT_TURNS
    m = _COUNT_RE.search(body)
    if m:
        try:
            limit = max(1, min(MAX_TURNS_SHOWN, int(m.group(1))))
        except ValueError:
            limit = DEFAULT_TURNS
        body = (body[: m.start()] + " " + body[m.end():]).strip()

    words = [w for w in re.split(r"[^\w'-]+", body.casefold()) if w]
    if words and words[0] in _STATS_WORDS:
        return "stats", "", limit
    if any(w in _STATS_WORDS for w in words) and not any(
            w in _READ_WORDS for w in words):
        return "stats", "", limit

    explicit = False
    if words and words[0] in _READ_WORDS:
        explicit = True
        words = words[1:]
    elif any(w in _READ_WORDS for w in words):
        explicit = True
        words = [w for w in words if w not in _READ_WORDS]

    target = " ".join(w for w in words
                      if w not in _FILLER and w not in _LIST_WORDS).strip()
    target = target.removesuffix("'s").strip()
    if not target and isinstance(params, dict):
        for key in ("guest", "name", "who", "person", "id"):
            cand = params.get(key)
            if isinstance(cand, str) and cand.strip():
                target = " ".join(cand.split())
                explicit = True     # the router named a person on purpose
                break
    if explicit:
        return "read", target, limit
    if target:
        return "guess", target, limit
    return "list", "", limit


# --------------------------------------------------------------------------- #
# the plugin
# --------------------------------------------------------------------------- #

class GuestsAdminPlugin(Plugin):
    name = "guests_admin"
    intents = ("guests", "guestlog", "guestusage")
    description = (
        "The owner's view of the guest chatbox: 'guests' lists every invited"
        " guest with their message count, last activity, consent and brief"
        " state; 'guests read wilma' shows that guest's recent conversation"
        " turns; 'guests stats' shows today's guest usage against the daily and"
        " global caps."
    )
    timeout = 60.0

    #: Zero brain calls. The self-declaration can only narrow the MANIFEST
    #: entry, and both say the same thing: a reply channel and nothing else.
    capabilities = (REPLY_CHANNEL,)

    def catalog_entries(self) -> list[dict]:
        # Per-mode descriptions so the router can discriminate. `parse` really
        # does answer three different questions (the listing, one guest's turns,
        # the usage counters), and reading a guest's words back is the one that
        # quotes someone else, so it must be pickable on purpose rather than by
        # landing on whichever sibling shared the line.
        return [
            {"intent": "guests", "description":
                "List every invited guest of the guest chatbox with message "
                "count, last activity, consent and brief state."},
            {"intent": "guestlog", "description":
                "Read one guest's recent conversation turns back to the owner "
                "('guests read wilma'). Quoted guest words, never kept in "
                "long-term memory."},
            {"intent": "guestusage", "description":
                "Guest usage against the caps: today's guest message counts "
                "versus the per-guest daily cap and the global cap."},
        ]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        # Owner-only, checked BEFORE any store is opened. There is no route
        # from the guest transport to the dispatcher, so this cannot trigger
        # today; it is the structural statement that if one were ever added,
        # guest records would still not be readable through it.
        source = getattr(msg, "source", "") or ""
        if source not in OWNER_SOURCES:
            _log.warning("guests_admin refused %s", log.kv(
                reason="non-owner-source", src=source or "?",
                chat=str(getattr(msg, "chat_id", ""))[:24]))
            return Reply(text=(
                "Guest records are owner-only. This request arrived from"
                f" '{source or 'an unknown transport'}', so nothing was read."
            ))

        mode, target, limit = parse(getattr(msg, "text", ""), params)
        try:
            snap = await ctx.tasks.run_sync(snapshot, getattr(ctx, "extras", {}))
        except Exception as e:  # noqa: BLE001 — a broken store is a sentence
            _log.warning("guests_admin snapshot failed: %s", e)
            return Reply(text="Couldn't read the guest records, so I'm showing"
                              " you nothing rather than a half-answer. Nothing"
                              " was changed. The reason is in my log.")

        now = time.time()
        if mode == "stats":
            return Reply(text=render_stats(snap, now))
        if mode in ("read", "guess"):
            guest, err = resolve(target, snap, strict=(mode == "read"))
            if guest is None:
                # A guess that matched nobody was a phrasing, not a name: show
                # the listing rather than an error about a word he didn't mean.
                return Reply(text=err or render_list(snap, now))
            try:
                doc = await ctx.tasks.run_sync(_load_transcript, guest["id"])
            except Exception as e:  # noqa: BLE001
                _log.warning("guests_admin transcript read failed: %s", e)
                return Reply(text=(f"Couldn't read {guest.get('name')}'s"
                                   " transcript. Nothing was changed and the"
                                   " reason is in my log."))
            # ephemeral=True: this is the one reply that can quote a guest, so
            # the dispatcher stores a placeholder rather than the text. See
            # "THE READ VIEW IS EPHEMERAL" above; pinned by the tests.
            return Reply(text=render_read(guest, doc, limit, now),
                         ephemeral=True)
        return Reply(text=render_list(snap, now))
