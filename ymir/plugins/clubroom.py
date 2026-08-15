"""clubroom — shared CLUB memory for one student-org group chat. Never person memory.

WHAT THIS IS
------------
A quiet, deterministic assistant for the SWANA club board's group chat. It
keeps three things and nothing else:

  * DECISIONS  — what the board decided, and the date it was decided.
  * ACTION ITEMS — what needs doing, who said out loud they'd do it, by when.
  * EVENTS     — a name and a date.

THE DESIGN CONSTRAINT (this is the feature, not a limitation)
-------------------------------------------------------------
It keeps CLUB memory, never PERSON memory. A board member must be able to ask
"what do you know about me" and get the literally-true answer "nothing — I
keep what the club decided". Everything below exists to make that true in the
CODE rather than in a prompt:

  * There is no member table, no per-person key, and no place to put one. The
    store (DATA/clubroom.json) holds exactly three lists of club records plus
    a reply counter. A person's NAME appears in exactly one field — the
    `owner` of a task somebody accepted out loud — and `_owner_of` refuses
    anything that looks like an identifier (digits, `@`, `+`), so a phone
    number or handle can never land there.
  * Nothing is captured passively. The store only ever receives text a human
    typed behind an explicit prefix (`decided:` / `task:` / `event:`) in a
    message that also addressed the assistant by name. Ordinary conversation
    is read, matched against the wake word, found not to be addressed, and
    dropped — no reply, no storage, no brain call.
  * No aggregates over people, ever: no completion rates, no counts per
    person, no "most active member". There is no code that groups by owner.
  * `_scrub_identifiers` runs over every stored string, so a phone number,
    email or @handle pasted into a decision is replaced before it reaches
    disk.
  * A deny filter (`sensitive_category`) runs BEFORE every write and drops
    anything touching health, sexual/romantic matters, personal finances,
    immigration or legal status, religious belief or practice, or precise
    location. Those come up in ordinary conversation in this room, and a
    stored note about any of them could genuinely harm someone.
  * Two erasure commands: `forget <name>` clears one person's name out of the
    log, `wipe club log` empties it entirely.

WHY IT NEVER TOUCHES THE ROUTER
-------------------------------
`Dispatcher.handle` writes every inbound message into memory.db (which feeds
facts extraction and the nightly rollups) and can route to ~53 plugins
including device control, finance and meds. A friends' group chat must reach
none of that. So this module is a MINI-DISPATCHER in the guestweb tradition:
`ymir/transports/imessage.py` hands club-chat rows to `group_hooks(ctx)` and
never to the dispatcher. This module makes ZERO brain calls, zero network
calls, and never touches `ctx.memory` — grep it: the words do not appear.

ADDRESSING (default is silence)
-------------------------------
It answers only when clearly addressed: the message starts with a wake word
(default "ymir"), or it is a threaded reply to one of its own messages.
Anything else in the room is ignored. Even when addressed, an unrecognized
line gets no reply — a casual mention of the name in conversation must not
produce noise.

COMMANDS (after the wake word)
------------------------------
    decided: <what was decided>
    task: <Name> — <what> by <date>          (name and date both optional)
    done: <words from an open item>
    event: <name> <date>
    open | decisions [words] | upcoming
    know <question>                          (offline corpus, with sources)
    forget <name> | wipe club log
    export | stop | start | help
    what do you know about me

COST
----
Zero Max-quota spend: every command is deterministic stdlib, and `know` reads
the local SQLite corpus index that `plugins/knowledge.py` already maintains.
The only cost is that each reply is an iMessage send from the owner's own
account, so a per-group daily reply cap applies (`daily_reply_cap`, default
30) with one plain refusal when it is hit, then silence for the day.

config.json extras block ("clubroom") — missing block means disabled:
    "clubroom": {
        "enabled": false,
        "chat_identifier": "chat123456789012345678",
        "chat_guid": "",
        "wake_words": ["ymir"],
        "daily_reply_cap": 30
    }
"""

from __future__ import annotations

import datetime as _dt
import re
import threading
from collections import deque
from pathlib import Path
from typing import Any

from .. import log
from ..capabilities import REPLY_CHANNEL
from ..config import DATA, WORK
from ..events import Message, Reply
from ..integrity import load_json_state
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.clubroom")

#: The one file this feature owns. Three club lists and a reply counter.
CLUB_PATH = DATA / "clubroom.json"

#: Must equal `ymir.transports.imessage.REPLY_MARKER` — it is how a club row
#: that is one of our OWN sends is recognized on the way back in. Duplicated
#: rather than imported so a plugin never imports a transport; the test suite
#: pins the two together.
REPLY_MARKER = "⚡"

DEFAULT_WAKE_WORDS = ("ymir",)
DEFAULT_DAILY_CAP = 30

#: Store bounds. Old rows fall off the front; a group chat must never be able
#: to grow this file without limit.
DECISION_CAP = 500
TASK_CAP = 300
EVENT_CAP = 200
TEXT_CAP = 280
OWNER_CAP = 24
#: Guids of our own recent messages, in memory only, so a threaded reply to
#: one of them counts as "addressed". Never persisted — it is transport
#: plumbing, not club memory.
OUR_GUID_CAP = 64

_STATE_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #

def _blank() -> dict[str, Any]:
    """The empty club log. Note what is NOT here: no members, no senders, no
    transcript, no per-person anything. There is nowhere to put one."""
    return {
        "version": 1,
        "decisions": [],   # {id, text, date}
        "tasks": [],       # {id, text, owner, due, done, date}
        "events": [],      # {id, text, date}
        "replies": {"date": "", "count": 0, "warned": False},
        "paused": False,
    }


def _rows(state: dict, key: str) -> list[dict]:
    val = state.get(key)
    return val if isinstance(val, list) else []


def _load() -> dict[str, Any]:
    """Read the club log; blank on first run or corruption (loudly, via the
    shared integrity loader — a corrupt file is preserved, never silently
    overwritten)."""
    loaded, status = load_json_state(CLUB_PATH, expect=dict, label="clubroom")
    if status != "ok" or not isinstance(loaded, dict):
        return _blank()
    state = _blank()
    for key in ("decisions", "tasks", "events"):
        state[key] = [r for r in _rows(loaded, key) if isinstance(r, dict)]
    rep = loaded.get("replies")
    if isinstance(rep, dict):
        state["replies"] = {
            "date": str(rep.get("date") or ""),
            "count": int(rep.get("count") or 0) if isinstance(
                rep.get("count"), (int, float)) else 0,
            "warned": bool(rep.get("warned")),
        }
    state["paused"] = bool(loaded.get("paused"))
    return state


def _save(state: dict) -> None:
    """Atomic temp+replace write (0600), per the repo's state-write rule."""
    try:
        write_json_atomic(CLUB_PATH, state)
    except OSError as e:
        _log.warning("clubroom state persist failed: %s", e)


def _next_id(rows: list[dict]) -> int:
    best = 0
    for r in rows:
        try:
            best = max(best, int(r.get("id") or 0))
        except (TypeError, ValueError):
            continue
    return best + 1


def _trim(rows: list[dict], cap: int) -> list[dict]:
    return rows[-cap:] if len(rows) > cap else rows


# --------------------------------------------------------------------------- #
# identifier scrubbing — nothing that names a person's channel reaches disk
# --------------------------------------------------------------------------- #

#: Anchored to a real 10-digit phone shape rather than "digits and
#: dashes", so an ISO date inside a club decision ("due 2026-09-02") is
#: never mistaken for a contact and blanked.
_PHONE = re.compile(
    r"(?<!\d)(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]?\d{3}"
    r"[\s.\-]?\d{4}(?!\d)")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_HANDLE = re.compile(r"(?<![\w.])@[A-Za-z0-9_]{2,}")
_URL = re.compile(r"https?://\S+")


def _scrub_identifiers(text: str) -> str:
    """Replace anything that addresses a PERSON directly. A first name is the
    only personal token this system stores, and only as a task owner. URLs go
    too — a share link can carry a per-person token in its path."""
    out = _EMAIL.sub("[contact]", text)
    out = _PHONE.sub("[contact]", out)
    out = _HANDLE.sub("[contact]", out)
    out = _URL.sub("[link]", out)
    return out


def _clean(text: str) -> str:
    """Normalize a payload for storage: scrub identifiers, flatten whitespace,
    strip stray punctuation, cap the length."""
    flat = re.sub(r"\s+", " ", _scrub_identifiers(str(text or ""))).strip()
    flat = flat.strip(" ,;:-—–")
    return flat[:TEXT_CAP].strip()


#: Function words, dropped before any keyword match. Two places need this and
#: both break without it: "what did we decide about the fundraiser" would
#: require the literal word "about" to appear in a stored decision, and the
#: corpus index falls back to an OR match when no document holds every term,
#: so a question phrased in English would match ANY document containing "the"
#: and dress a miss up as a hit. Stripping these is what lets "not in the
#: corpus" actually happen — which this club needs more than it needs a
#: confident wrong answer on a slide.
_STOPWORDS = frozenset("""
a an the of in on at to for from by with about into over after before is are
was were be been being do does did what who whom whose when where why how
and or but if then than that this these those it its as we us our you your
i my me can could should would will shall may might must tell know
anything something more info information stuff thing things
""".split())


def _keywords(text: str) -> list[str]:
    """Content words from a query: >2 chars, no function words."""
    return [w for w in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if len(w) > 2 and w not in _STOPWORDS]


# --------------------------------------------------------------------------- #
# the sensitive-category deny filter (runs before every write)
# --------------------------------------------------------------------------- #
#
# Two tiers, because a blanket keyword list would break the club and a
# person-only rule would miss the plainest sentences:
#
#   _HARD   — predicates that state something personal on their own. There is
#             no club-record use for "fasting", "her ex", "his meds", so they
#             drop regardless of context.
#   _TOPIC  — nouns the club legitimately programs around (halal catering, a
#             Sunni–Shia panel, a mosque venue, the Nowruz budget). They drop
#             only when the line ALSO refers to an individual.
#
# Person markers deliberately exclude "we/us/our": collective club language
# must stay loggable, which is what keeps "decided: we're ordering halal"
# working while "he only eats halal" is refused.

_HARD: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("health", re.compile(
        r"\b(?:meds|medication|prescription|therapy|therapist|counseling|"
        r"depress\w*|anxiety|panic attack|migraine|hospitaliz\w*|hospital|"
        r"clinic|urgent care|surgery|surgeries|diagnos\w*|chemo\w*|"
        r"pregnan\w*|miscarriage|abortion|\bhiv\b|\bstd\b|\bsti\b|suicid\w*|"
        r"self.harm|overdose|psychiatric|antidepressant|bipolar|eating "
        r"disorder|in and out of the (?:hospital|clinic)|"
        r"health (?:stuff|issues|thing)|mental health)", re.I)),
    ("romantic", re.compile(
        r"\b(?:boyfriend|girlfriend|situationship|hook(?:ed|ing) up|hookup|"
        r"sleeping with|broke up|break-?up|divorc\w*|cheat(?:ed|ing) on|"
        r"nudes|virgin|bisexual|lesbian|\bgay\b|closeted|came out as|"
        r"coming out|sexual\w*|seeing someone|(?:his|her|their|my) ex\b)",
        re.I)),
    ("finances", re.compile(
        r"\b(?:can'?t afford|cannot afford|couldn'?t afford|broke till|"
        r"broke until|paycheck|financial aid|fafsa|food stamps|snap benefits|"
        r"evicted|homeless|bankrupt\w*|credit score|bank account|"
        r"social security number|\bssn\b|money'?s tight|short on cash|"
        r"venmo|cash ?app|zelle|spot (?:him|her|them|me)|pay (?:me|him|her|"
        r"them) back|(?:his|her|their|my) (?:rent|tuition|loans?|debt))",
        re.I)),
    ("immigration_legal", re.compile(
        r"\b(?:undocumented|green card|permanent resident|asylum|deport\w*|"
        r"uscis|visa|i-20|work permit|immigration status|out of status|daca|"
        r"naturaliz\w*|citizenship (?:test|interview|application)|"
        r"refugee status|\bdui\b|arrested|court date|probation|parole|"
        r"restraining order|subpoena|lawsuit|"
        r"can'?t (?:travel|leave the country|fly back)|"
        r"waiting on (?:his|her|their|the) (?:papers|paperwork|status|"
        r"interview)|(?:papers|paperwork) (?:clear|come through|go through))",
        re.I)),
    # `ICE` the agency, case-sensitive so "ice cream" and "iced tea" are safe.
    ("immigration_legal", re.compile(r"\bICE\b")),
    ("religion", re.compile(
        r"\b(?:fasting|fasts|praying|says (?:his|her|their) prayers|hijab|"
        r"niqab|headscarf|jummah|converted to|convert(?:ed)? from|"
        r"practicing (?:muslim|christian|jew\w*)|observant|devout|"
        r"atheist|agnostic|non-?believer|doesn'?t drink|does not drink|"
        r"keeps (?:halal|kosher)|not (?:really )?religious)", re.I)),
    # Street address, in two shapes. Unambiguous suffixes match in any case;
    # suffixes that are also ordinary English words ("place", "way", "court")
    # additionally require a Capitalized street name in front, so
    # "catering from the place on Nolensville" is not read as an address.
    ("location", re.compile(
        r"\b\d{1,5}\s+(?:[\w.'-]+\s+){0,2}"
        r"(?:street|avenue|boulevard|blvd|parkway|pkwy|terrace|"
        r"ave|rd|road|ln|lane|dr|drive|pike)\b", re.I)),
    ("location", re.compile(
        r"\b\d{1,5}\s+(?:[A-Z][\w.'-]*\s+){1,2}"
        r"(?:Ct|Court|Way|Pl|Place|Cir|Circle|Sq|Square)\b")),
    ("location", re.compile(
        r"\b(?:lives? (?:at|on|in)|address is|(?:his|her|their|my) address|"
        r"apt\.?\s*#?\s*\d|apartment\s*#?\s*\d|dorm room|room\s+\d{3}|"
        r"staying (?:at|with)|dropped a pin|share(?:d)? (?:my|his|her|their) "
        r"location|(?:his|her|their|my) place\b)", re.I)),
)

_TOPIC: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("health", re.compile(
        r"\b(?:sick|ill|unwell|flu|covid|doctor|appointment|injur\w*|"
        r"concussion|recovering|burnout|burnt out|insomnia|exhausted|"
        r"not feeling (?:well|great|good)|under the weather)", re.I)),
    ("romantic", re.compile(
        r"\b(?:dating|went on a date|crush|flirt\w*|engaged|married|"
        r"\bex\b|ex-\w+)", re.I)),
    ("finances", re.compile(
        r"\b(?:afford|broke|rent|tuition|loans?|debt|scholarship|insurance|"
        r"can'?t pay|couldn'?t pay|money)", re.I)),
    ("immigration_legal", re.compile(
        r"\b(?:immigration|papers|paperwork|embassy|consulate|border|"
        r"legal trouble|lawyer|attorney|charges|status|passport|abroad|"
        r"out of the country|(?:can|can'?t|cannot|couldn'?t) (?:fly|travel|"
        r"leave|come back|re-?enter))", re.I)),
    ("religion", re.compile(
        r"\b(?:mosque|masjid|church|synagogue|temple|quran|qur'an|bible|"
        r"torah|imam|priest|rabbi|muslim|christian|jewish|shia|sunni|"
        r"alawite|druze|alevi|maghrib|halal|kosher|faith|religio\w*|"
        r"pray\w*|believe in god|alcohol|drinking|dua|salah|namaz|taraweeh|"
        r"wudu|devout|practicing (?:one|muslim|christian|jew))", re.I)),
    ("location", re.compile(
        r"\b(?:address|apartment|dorm|neighborhood|zip code|"
        r"where (?:he|she|they) (?:live|stay))", re.I)),
)

#: Individual references. "we/us/our" is absent ON PURPOSE — see above.
_PRONOUN = re.compile(
    r"\b(?:he|him|his|she|her|hers|they|them|their|theirs|i|me|my|mine|"
    r"you|your|yours|someone|somebody|anyone|nobody)\b", re.I)

#: A capitalized token acting like a person: `Layla's`, `Yusuf is`, `Sara can't`.
_NAME_LIKE = re.compile(
    r"\b([A-Z][a-z]{1,15})(?:['’]s\b|\s+(?:is|isn't|was|wasn't|has|hasn't|"
    r"had|can't|cannot|won't|doesn't|don't|needs|got|gets|feels|felt|lives|"
    r"works|said|says|moved|started|quit|missed|wants|keeps)\b)")

#: Capitalized words that are club nouns, months or event names rather than
#: people — they must not make `_NAME_LIKE` fire and turn a topic word into a
#: refusal. Nowruz/Ramadan/Eid/Iftar are EVENTS this club programs.
_NOT_A_NAME = frozenset("""
board club meeting room event budget ballroom panel dinner table deadline form
request date night day week month semester year fundraiser bazaar showcase
nowruz ramadan eid iftar suhoor mehregan yalda ashura muharram hanukkah easter
january february march april may june july august september october november
december monday tuesday wednesday thursday friday saturday sunday
belmont bruinlink sga swana massey curb beaman everyone anyone nobody someone
""".split())


def _mentions_a_person(text: str) -> bool:
    """Whether the line refers to an individual (not to the club as a whole)."""
    if _PRONOUN.search(text):
        return True
    for m in _NAME_LIKE.finditer(text):
        if m.group(1).lower() not in _NOT_A_NAME:
            return True
    return False


def sensitive_category(text: str) -> str | None:
    """The category a line would leak, or None when it is safe to store.

    Health, sexual/romantic matters, personal finances, immigration or legal
    status, religious belief or practice, and precise location. In a SWANA
    space the last three in particular arrive in ordinary conversation, and a
    stored note about any of them could genuinely harm someone — so the write
    is refused rather than trimmed.
    """
    raw = str(text or "")
    for name, pattern in _HARD:
        if pattern.search(raw):
            return name
    if _mentions_a_person(raw):
        for name, pattern in _TOPIC:
            if pattern.search(raw):
                return name
    return None


# --------------------------------------------------------------------------- #
# dates — deterministic, no model, no network
# --------------------------------------------------------------------------- #

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_MON_D_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\b", re.I)
_D_MON_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
    r"(?:,?\s*(\d{4}))?\b", re.I)
_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_LEAD_CONNECTOR = re.compile(r"[\s,]*\b(?:by|on|due|before)\s*$", re.I)


def today() -> _dt.date:
    """Local date. A hook so tests are deterministic."""
    return _dt.date.today()


def _mk(year: int, month: int, day: int) -> _dt.date | None:
    try:
        return _dt.date(year, month, day)
    except ValueError:
        return None


def _roll_forward(month: int, day: int, ref: _dt.date) -> _dt.date | None:
    """A bare `Feb 10` means the next Feb 10 that has not already passed."""
    for year in (ref.year, ref.year + 1):
        cand = _mk(year, month, day)
        if cand and cand >= ref:
            return cand
    return _mk(ref.year, month, day)


def extract_date(text: str, ref: _dt.date | None = None) -> tuple[str, str]:
    """Pull one date out of a line. Returns (iso_or_empty, text_without_it)."""
    ref = ref or today()
    raw = str(text or "")
    for pattern, kind in (
        (_ISO_RE, "iso"), (_MON_D_RE, "mon_d"),
        (_D_MON_RE, "d_mon"), (_SLASH_RE, "slash"),
    ):
        m = pattern.search(raw)
        if not m:
            continue
        found: _dt.date | None = None
        if kind == "iso":
            found = _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        elif kind in ("mon_d", "d_mon"):
            mon_txt = m.group(1) if kind == "mon_d" else m.group(2)
            day_txt = m.group(2) if kind == "mon_d" else m.group(1)
            month = _MONTHS.get(mon_txt.lower()[:3], 0)
            day = int(day_txt)
            year = m.group(3)
            found = (_mk(int(year), month, day) if year
                     else _roll_forward(month, day, ref))
        else:
            month, day = int(m.group(1)), int(m.group(2))
            if month > 12:
                continue
            year = m.group(3)
            if year:
                yy = int(year)
                found = _mk(2000 + yy if yy < 100 else yy, month, day)
            else:
                found = _roll_forward(month, day, ref)
        if found is None:
            continue
        head = _LEAD_CONNECTOR.sub("", raw[:m.start()])
        rest = re.sub(r"\s+", " ", (head + " " + raw[m.end():])).strip()
        return found.isoformat(), rest.strip(" ,;:-—–")
    return "", raw.strip()


def _days_until(iso: str, ref: _dt.date | None = None) -> int | None:
    ref = ref or today()
    try:
        return (_dt.date.fromisoformat(iso) - ref).days
    except (TypeError, ValueError):
        return None


def _when(iso: str, ref: _dt.date | None = None) -> str:
    days = _days_until(iso, ref)
    if days is None:
        return "no date"
    if days == 0:
        return f"{iso} (today)"
    if days > 0:
        return f"{iso} (in {days}d)"
    return f"{iso} ({-days}d overdue)"


# --------------------------------------------------------------------------- #
# task owners — the one place a person's name is allowed
# --------------------------------------------------------------------------- #

_OWNER_SPLIT = re.compile(r"\s*(?:—|–|-{1,2}|:)\s+")
_IDENTIFIER_ISH = re.compile(r"[\d@+]")

#: Imperatives that appear where a name would ("task: book — the ballroom").
#: Without this the left side of the dash becomes a bogus "owner".
_NOT_AN_OWNER = frozenset("""
book buy print order send email post get make call ask bring set put do draft
submit reserve confirm check finish design write pay pick clean run text
remind update plan find contact invite bring pick grab drop fix build set
""".split())


def _owner_of(payload: str) -> tuple[str, str]:
    """Split `Yusuf — book the ballroom` into ("Yusuf", "book the ballroom").

    The owner is a bare first name a human typed, and NOTHING else. It is
    never inferred from who was speaking (that would be a person model built
    by surveillance), and anything containing a digit, `@` or `+` is refused
    outright and dropped — a phone number or handle must not be storable here
    even by accident. No owner is a perfectly good task.
    """
    parts = _OWNER_SPLIT.split(payload, maxsplit=1)
    if len(parts) != 2:
        return "", payload
    left, right = parts[0].strip(), parts[1].strip()
    if not left or not right:
        return "", payload
    if len(left) > OWNER_CAP or len(left.split()) > 2:
        return "", payload
    if _IDENTIFIER_ISH.search(left):
        # Looks like an identifier, not a name: drop the whole left side
        # rather than store it, and keep the task itself.
        return "", right
    if not re.fullmatch(r"[A-Za-z][A-Za-z.'’-]*(?: [A-Za-z][A-Za-z.'’-]*)?",
                        left):
        return "", payload
    words = left.split()
    if words[0].lower() in _NOT_AN_OWNER:
        return "", payload
    # A two-word owner must read like a name ("Sara K"), not like a phrase
    # ("buy cups"); a one-word owner is taken as typed, lowercase and all.
    if len(words) == 2 and not all(w[:1].isupper() for w in words):
        return "", payload
    return left[:OWNER_CAP], right


# --------------------------------------------------------------------------- #
# command parsing
# --------------------------------------------------------------------------- #

def _wake_pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    alts = "|".join(re.escape(w) for w in words if w)
    return re.compile(rf"^\s*@?(?:{alts})\b[\s,:.—–-]*", re.I)


def strip_wake(text: str, words: tuple[str, ...]) -> str | None:
    """The remainder after the wake word, or None when not addressed."""
    if not words:
        return None
    m = _wake_pattern(words).match(text or "")
    return text[m.end():].strip() if m else None


_CMD_DECIDE = re.compile(r"^(?:decided|decision|decide)\s*[:\-—–]\s*(.+)$", re.I | re.S)
_CMD_TASK = re.compile(r"^(?:task|todo|to-do|action)\s*[:\-—–]\s*(.+)$", re.I | re.S)
_CMD_DONE = re.compile(r"^(?:done|closed|finished)\s*[:\-—–]\s*(.+)$", re.I | re.S)
_CMD_EVENT = re.compile(r"^(?:event|date)\s*[:\-—–]\s*(.+)$", re.I | re.S)
_CMD_KNOW = re.compile(r"^(?:know|lookup|look up|corpus)\b\s*(.*)$", re.I | re.S)
_CMD_FORGET = re.compile(r"^forget\s+(?:me\s+as\s+)?([A-Za-z][A-Za-z.'’-]{0,23})\s*$", re.I)

_ABOUT_ME = re.compile(
    r"\b(?:what do you know about me|know about me|what do you have on me|"
    r"what have you got on me|do you keep notes on me|what do you store about me)\b",
    re.I)
_WIPE = re.compile(r"^(?:wipe|erase|delete|clear)\s+(?:the\s+)?(?:club\s+)?log\b", re.I)
_STOP = re.compile(r"^(?:stop|pause|mute|quiet|shut up|off)\b", re.I)
_START = re.compile(r"^(?:start|resume|unmute|wake up|on)\b", re.I)
_OPEN = re.compile(r"^(?:open|outstanding|todos|to-dos|tasks|what'?s open)\b", re.I)
_DECISIONS = re.compile(r"^(?:decisions|log|what did we decide)\b\s*(.*)$", re.I | re.S)
_UPCOMING = re.compile(r"^(?:upcoming|events|calendar|dates)\b", re.I)
_HELP = re.compile(r"^(?:help|commands|\?)\s*$", re.I)
_EXPORT = re.compile(r"^export\b", re.I)

HELP_TEXT = (
    "Club log commands (say my name first):\n"
    "decided: <what we decided>\n"
    "task: <Name> — <what> by <date>\n"
    "done: <words from an open item>\n"
    "event: <name> <date>\n"
    "open | decisions <words> | upcoming\n"
    "know <question>  (offline corpus, with sources)\n"
    "forget <name> | wipe club log | export | stop\n"
    "I keep decisions, action items and dates. Nothing about people."
)

ABOUT_ME_TEXT = (
    "Nothing. I don't keep anything about people — no profile, no notes, no "
    "message history, no activity stats. I store what the club decided, what "
    "needs doing, and when things are happening. A first name shows up only "
    "on a task someone took on out loud, and 'forget <name>' clears that."
)

#: `_know` runs under the state lock and cannot do file IO there, so it returns
#: this marker and the async layer expands it into a corpus answer. Never
#: stored, never sent — `_AsyncClubRoom._command` always replaces it.
_CORPUS_SENTINEL_PREFIX = "\x00corpus\x00"

REFUSAL_TEXT = (
    "Not logging that — it reads as personal information about someone "
    "(health, money, immigration or legal status, religion, relationships or "
    "where someone is). Nothing was stored. Club decisions, action items and "
    "dates only."
)


# --------------------------------------------------------------------------- #
# the mini-dispatcher
# --------------------------------------------------------------------------- #

class ClubRoom:
    """Handles one group chat's rows. Instantiated by `group_hooks(ctx)` and
    called by the iMessage transport INSTEAD of the dispatcher."""

    def __init__(self, ctx: Context, cfg: dict | None = None):
        self.ctx = ctx
        cfg = cfg if isinstance(cfg, dict) else {}
        words = cfg.get("wake_words")
        parsed = tuple(
            str(w).strip().lower() for w in words
            if isinstance(w, str) and str(w).strip()
        ) if isinstance(words, (list, tuple)) else ()
        self.wake_words = parsed or DEFAULT_WAKE_WORDS
        try:
            cap = int(cfg.get("daily_reply_cap", DEFAULT_DAILY_CAP))
        except (TypeError, ValueError):
            cap = DEFAULT_DAILY_CAP
        self.daily_cap = cap if cap > 0 else DEFAULT_DAILY_CAP
        # The club may search only a corpus named inside its own capability
        # block. Falling back to the owner's global knowledge root would expose
        # every configured personal document to the group.
        self.corpus_dir = str(cfg.get("corpus_dir") or "").strip()
        self._our_guids: deque[str] = deque(maxlen=OUR_GUID_CAP)

    # -- entry point ---------------------------------------------------------

    async def __call__(self, row: dict, send) -> None:
        """One chat.db row from the club chat. Never raises, never posts a
        traceback into the board chat: on any failure it stays silent."""
        try:
            out = await self._reply_for(row)
        except Exception:  # noqa: BLE001 — silence beats a stack trace in a friends' chat
            _log.exception("clubroom row failed")
            return
        if out.startswith(_CORPUS_SENTINEL_PREFIX):
            # Only `_AsyncClubRoom` expands the marker; the plain class must
            # never put it on the wire.
            _log.warning("clubroom corpus marker reached the send path")
            return
        if out:
            try:
                await send(out)
            except Exception:  # noqa: BLE001
                _log.exception("clubroom send failed")

    async def _reply_for(self, row: dict) -> str:
        text = str(row.get("text") or "").strip()
        if not text:
            return ""
        # Our own outbound message coming back around: remember its guid so a
        # threaded reply to it counts as addressing us, and say nothing.
        if row.get("is_from_me") and text.startswith(REPLY_MARKER):
            guid = row.get("guid")
            if isinstance(guid, str) and guid:
                self._our_guids.append(guid)
            return ""
        origin = row.get("thread_origin")
        replied_to_us = bool(origin) and origin in self._our_guids
        body = strip_wake(text, self.wake_words)
        if body is None:
            if not replied_to_us:
                return ""          # ordinary conversation: silence, no storage
            body = text.strip()
        return await self._command(body)

    # -- quota ---------------------------------------------------------------

    def _charge(self, state: dict) -> str:
        """Consume one reply from today's allowance. 'ok' | 'warn' | 'silent'."""
        rep = state.get("replies")
        if not isinstance(rep, dict):
            rep = {"date": "", "count": 0, "warned": False}
            state["replies"] = rep
        stamp = today().isoformat()
        if rep.get("date") != stamp:
            rep["date"], rep["count"], rep["warned"] = stamp, 0, False
        if int(rep.get("count") or 0) >= self.daily_cap:
            if rep.get("warned"):
                return "silent"
            rep["warned"] = True
            return "warn"
        rep["count"] = int(rep.get("count") or 0) + 1
        return "ok"

    # -- commands ------------------------------------------------------------

    async def _command(self, body: str) -> str:
        body = body.strip()
        if not body:
            return ""
        with _STATE_LOCK:
            state = _load()
            # The kill switch is never rate-limited and always works, paused
            # or not — "he can stop it instantly from the chat".
            if _STOP.match(body):
                state["paused"] = True
                _save(state)
                return "Stopped. Say my name and 'start' to bring me back."
            if _START.match(body):
                was = bool(state.get("paused"))
                state["paused"] = False
                _save(state)
                return "Back on." if was else "Already on."
            if state.get("paused"):
                return ""
            out, dirty = self._dispatch(body, state)
            if not out:
                if dirty:
                    _save(state)
                return ""
            charge = self._charge(state)
            # The cap bounds how many iMessages the owner's account SENDS, not
            # what the club may record: a decision typed after the cap is hit
            # is still logged, it just gets no confirmation back. Losing a
            # decision to a rate limit would be the worse failure.
            if charge == "silent":
                _save(state)
                return ""
            if charge == "warn":
                _save(state)   # the write, if any, still landed
                return (
                    f"Daily reply cap reached ({self.daily_cap}). I'll go quiet "
                    "until tomorrow so this doesn't spam the chat."
                )
            _save(state)
            return out

    def _dispatch(self, body: str, state: dict) -> tuple[str, bool]:
        """Pure command handling against `state`. Returns (reply, state_changed)."""
        if _HELP.match(body):
            return HELP_TEXT, False
        if _ABOUT_ME.search(body):
            return ABOUT_ME_TEXT, False
        if _WIPE.match(body):
            return self._wipe(state), True
        m = _CMD_FORGET.match(body)
        if m:
            return self._forget(state, m.group(1)), True
        m = _CMD_DECIDE.match(body)
        if m:
            return self._decide(state, body, m.group(1))
        m = _CMD_TASK.match(body)
        if m:
            return self._task(state, body, m.group(1))
        m = _CMD_DONE.match(body)
        if m:
            return self._done(state, m.group(1))
        m = _CMD_EVENT.match(body)
        if m:
            return self._event(state, body, m.group(1))
        m = _CMD_KNOW.match(body)
        if m:
            return self._know(m.group(1)), False
        if _OPEN.match(body):
            return self._open(state), False
        m = _DECISIONS.match(body)
        if m:
            return self._decisions(state, m.group(1)), False
        if _UPCOMING.match(body):
            return self._upcoming(state), False
        if _EXPORT.match(body):
            return self._export(state), False
        # Addressed but not a command — a casual mention of the name. Silence.
        return "", False

    # -- writes (each one passes the deny filter first) ----------------------

    def _decide(self, state: dict, raw: str, payload: str) -> tuple[str, bool]:
        cat = sensitive_category(raw)
        if cat:
            _log.info("clubroom refused a write %s", log.kv(category=cat))
            return REFUSAL_TEXT, False
        text = _clean(payload)
        if not text:
            return "Nothing to log — say 'decided: <what we decided>'.", False
        rows = _rows(state, "decisions")
        stamp = today().isoformat()
        rows.append({"id": _next_id(rows), "text": text, "date": stamp})
        state["decisions"] = _trim(rows, DECISION_CAP)
        return f"Logged decision #{state['decisions'][-1]['id']} ({stamp}): {text}", True

    def _task(self, state: dict, raw: str, payload: str) -> tuple[str, bool]:
        cat = sensitive_category(raw)
        if cat:
            _log.info("clubroom refused a write %s", log.kv(category=cat))
            return REFUSAL_TEXT, False
        owner, rest = _owner_of(payload.strip())
        due, rest = extract_date(rest)
        text = _clean(rest)
        if not text:
            return "Nothing to add — say 'task: <Name> — <what> by <date>'.", False
        rows = _rows(state, "tasks")
        rows.append({
            "id": _next_id(rows), "text": text, "owner": owner,
            "due": due, "done": False, "date": today().isoformat(),
        })
        state["tasks"] = _trim(rows, TASK_CAP)
        item = state["tasks"][-1]
        who = f"{owner}: " if owner else ""
        when = f" (due {due})" if due else " (no due date)"
        return f"Open item #{item['id']} — {who}{text}{when}", True

    def _event(self, state: dict, raw: str, payload: str) -> tuple[str, bool]:
        cat = sensitive_category(raw)
        if cat:
            _log.info("clubroom refused a write %s", log.kv(category=cat))
            return REFUSAL_TEXT, False
        when, rest = extract_date(payload.strip())
        text = _clean(rest)
        if not text:
            return "Nothing to add — say 'event: <name> <date>'.", False
        if not when:
            return f"No date I could read in that. Try 'event: {text} Mar 20'.", False
        rows = _rows(state, "events")
        rows.append({"id": _next_id(rows), "text": text, "date": when})
        state["events"] = _trim(rows, EVENT_CAP)
        return f"Event #{state['events'][-1]['id']}: {text} — {_when(when)}", True

    def _done(self, state: dict, needle: str) -> tuple[str, bool]:
        words = _keywords(needle)
        rows = _rows(state, "tasks")
        for item in reversed(rows):
            if item.get("done"):
                continue
            hay = f"{item.get('text', '')} {item.get('owner', '')}".lower()
            if words and all(w in hay for w in words):
                item["done"] = True
                return f"Closed #{item.get('id')}: {item.get('text', '')}", True
        return f"No open item matches '{_clean(needle)}'.", False

    # -- reads ---------------------------------------------------------------

    def _open(self, state: dict) -> str:
        items = [t for t in _rows(state, "tasks") if not t.get("done")]
        if not items:
            return "Nothing open."
        items.sort(key=lambda t: (t.get("due") or "9999-99-99", t.get("id") or 0))
        lines = ["Open items:"]
        for t in items[:15]:
            who = f"{t['owner']} — " if t.get("owner") else ""
            when = f" — {_when(t['due'])}" if t.get("due") else ""
            lines.append(f"#{t.get('id')} {who}{t.get('text', '')}{when}")
        return "\n".join(lines)

    def _decisions(self, state: dict, query: str) -> str:
        rows = _rows(state, "decisions")
        words = _keywords(query)
        if words:
            rows = [d for d in rows
                    if all(w in str(d.get("text", "")).lower() for w in words)]
        if not rows:
            return ("Nothing in the log matches that."
                    if words else "No decisions logged yet.")
        lines = ["Decisions:"] if not words else [f"Decisions matching '{_clean(query)}':"]
        for d in rows[-5:]:
            lines.append(f"{d.get('date', '?')} — {d.get('text', '')}")
        return "\n".join(lines)

    def _upcoming(self, state: dict) -> str:
        stamp = today().isoformat()
        rows = [e for e in _rows(state, "events") if str(e.get("date", "")) >= stamp]
        if not rows:
            return "Nothing on the calendar."
        rows.sort(key=lambda e: str(e.get("date", "")))
        lines = ["Upcoming:"]
        for e in rows[:10]:
            lines.append(f"{e.get('text', '')} — {_when(str(e.get('date', '')))}")
        return "\n".join(lines)

    def _know(self, query: str) -> Any:
        query = (query or "").strip()
        if not query:
            return "Ask me something — 'know <question>' searches the local corpus."
        return _CORPUS_SENTINEL_PREFIX + query

    # -- erasure -------------------------------------------------------------

    def _forget(self, state: dict, name: str) -> str:
        name = name.strip()
        if not name:
            return "Say 'forget <name>'."
        pattern = re.compile(rf"\b{re.escape(name)}\b", re.I)
        touched = 0
        for t in _rows(state, "tasks"):
            if str(t.get("owner", "")).strip().lower() == name.lower():
                t["owner"] = ""
                touched += 1
            new = pattern.sub("someone", str(t.get("text", "")))
            if new != t.get("text"):
                t["text"] = new
                touched += 1
        for key in ("decisions", "events"):
            for r in _rows(state, key):
                new = pattern.sub("someone", str(r.get("text", "")))
                if new != r.get("text"):
                    r["text"] = new
                    touched += 1
        if not touched:
            return f"Nothing in the log carries that name. {name} isn't in there."
        return (f"Cleared that name from {touched} record(s). The club log keeps "
                "the decisions and items, just not the name.")

    def _wipe(self, state: dict) -> str:
        counts = (len(_rows(state, "decisions")), len(_rows(state, "tasks")),
                  len(_rows(state, "events")))
        state["decisions"], state["tasks"], state["events"] = [], [], []
        return (f"Club log wiped — {counts[0]} decisions, {counts[1]} action "
                f"items, {counts[2]} events removed. Not recoverable.")

    # -- export (the transition binder every officer guide asks for) ---------

    def _export(self, state: dict) -> str:
        stamp = today().isoformat()
        lines = [f"# Club log — exported {stamp}", ""]
        lines.append("## Decisions")
        for d in _rows(state, "decisions"):
            lines.append(f"- {d.get('date', '?')} — {d.get('text', '')}")
        lines.append("")
        lines.append("## Action items")
        for t in _rows(state, "tasks"):
            mark = "x" if t.get("done") else " "
            who = f"{t['owner']} — " if t.get("owner") else ""
            due = f" (due {t['due']})" if t.get("due") else ""
            lines.append(f"- [{mark}] {who}{t.get('text', '')}{due}")
        lines.append("")
        lines.append("## Events")
        for e in _rows(state, "events"):
            lines.append(f"- {e.get('date', '?')} — {e.get('text', '')}")
        lines.append("")
        lines.append("Club decisions, action items and dates only — this file "
                     "holds nothing about individuals beyond names on items "
                     "they took on.")
        path = WORK / f"clubroom-export-{stamp}.md"
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_text("\n".join(lines), encoding="utf-8")
        except OSError as e:
            _log.warning("clubroom export failed: %s", e)
            return "Couldn't write the export file."
        return (f"Wrote the club log to {path} — "
                f"{len(_rows(state, 'decisions'))} decisions, "
                f"{len(_rows(state, 'tasks'))} items, "
                f"{len(_rows(state, 'events'))} events.")


def _corpus_terms(query: str) -> str:
    """The searchable content of a question (see `_STOPWORDS`)."""
    kept = _keywords(query)
    return " ".join(kept) if kept else query


async def _corpus_answer(ctx: Context, query: str, corpus_dir: str) -> str:
    """Cited snippets from the offline knowledge corpus. Zero LLM calls, zero
    network. Says 'not in the corpus' rather than improvising — a confidently
    wrong history answer ends up on a slide."""
    if not corpus_dir:
        return "The club reference corpus is not configured."
    try:
        from .knowledge import _search, format_hit
    except Exception:  # noqa: BLE001
        return "The reference corpus isn't available on this machine."
    root = Path(corpus_dir).expanduser()
    hits = await ctx.tasks.run_sync(_search, root, _corpus_terms(query))
    if not hits:
        return f"Not in the corpus: '{query}'. I won't guess at it."
    lines = [f"From the corpus on '{query}':"]
    lines += [f"{i}. {format_hit(h)}" for i, h in enumerate(hits[:3], 1)]
    return "\n".join(lines)


class _AsyncClubRoom(ClubRoom):
    """ClubRoom plus the one command that needs to await: the corpus lookup."""

    async def _command(self, body: str) -> str:
        out = await super()._command(body)
        if out.startswith(_CORPUS_SENTINEL_PREFIX):
            query = out[len(_CORPUS_SENTINEL_PREFIX):]
            return await _corpus_answer(self.ctx, query, self.corpus_dir)
        return out


class _ClubContext:
    """The only owner-side capability a club handler receives."""

    __slots__ = ("tasks",)

    def __init__(self, tasks):
        self.tasks = tasks


def club_config(ctx_or_extras) -> dict:
    """The `clubroom` config block, or {} when absent/disabled."""
    extras = getattr(ctx_or_extras, "extras", ctx_or_extras)
    if not isinstance(extras, dict):
        return {}
    block = extras.get("clubroom")
    if not isinstance(block, dict) or block.get("enabled") is not True:
        return {}
    return block


def group_hooks(ctx: Context):
    """The mini-dispatcher the iMessage transport calls for club-chat rows.

    Handed a raw row dict and an async `send(text)` closure. It is given no
    dispatcher, no memory, no notify and no brain — the guestweb precedent.
    """
    return _AsyncClubRoom(_ClubContext(ctx.tasks), club_config(ctx))


# --------------------------------------------------------------------------- #
# discovery anchor
# --------------------------------------------------------------------------- #

class ClubRoomPlugin(Plugin):
    """Deliberately UNROUTABLE: `intents = ()`.

    The club log must be reachable only from its own group chat through
    `group_hooks`, never through the LLM router that fronts ~53 plugins — a
    misroute on a stray sentence in a friends' chat is exactly the blast
    radius this design refuses. The class exists so the plugin is discovered,
    so its capability declaration is stated in code, and so boot logs say
    whether the club chat is configured. It registers no scheduler jobs and
    sends no proactive messages: it speaks only in reply to a message that
    addressed it.
    """

    name = "clubroom"
    intents: tuple[str, ...] = ()
    description = (
        "Shared club memory (decisions, action items, events) for one group "
        "chat. Not routable — the group chat reaches it through its own "
        "mini-dispatcher, never the router."
    )
    #: Narrowing-only declaration. Even with no MANIFEST entry this resolves to
    #: {reply-channel} alone: no reads, no search, no network, no mailbox.
    capabilities = (REPLY_CHANNEL,)

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        # Unreachable (no intents). Answers honestly if that ever changes.
        return Reply(text=(
            "The club log lives in the club group chat — say my name there, "
            "then 'help'."
        ))

    async def startup(self, ctx: Context) -> None:
        cfg = club_config(ctx)
        if not cfg:
            _log.info("clubroom disabled — no group chat wired")
            return
        _log.info("clubroom ready %s", log.kv(
            wake=",".join(_AsyncClubRoom(ctx, cfg).wake_words),
            cap=_AsyncClubRoom(ctx, cfg).daily_cap,
            proactive="never",
        ))
