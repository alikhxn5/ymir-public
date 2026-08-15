"""Conversation memory — the thing Jarvis never had.

SQLite-backed per-chat history. Every inbound message and outbound reply is
recorded; the brain gets the recent window on every call so "refine that"
and "what did I just ask" work. Writes are tiny and synchronous (WAL mode),
safe to call from the event loop.

**Recall (roadmap Pillar 3).** Learnings used to be rendered by taking the 40
most recent rows, joining them and cutting the string at 900 chars — so a
lesson silently stopped applying once enough newer ones piled up, and ordering
was recency, never relevance. Now every lesson is a *structured* row (tags,
optional linked plugin/intent, weight, pinned) and injection is **relevance
gated**: a cheap deterministic score (keyword/tag/intent overlap, reinforcement
weight, recency only as a tiebreaker) picks which lessons get their full text,
everything else stays as a one-line INDEX entry, and anything that doesn't fit
is dropped *whole* with a log line — never a mid-sentence truncation. No LLM
call is involved: selection is pure Python set math (Ymir's brain costs 60-90s
per call, so per-message model calls for recall are off the table).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from pathlib import Path

from . import log
from .config import DATA
from .util import harden_private_dir, harden_private_file

_log = log.get("memory")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    source  TEXT NOT NULL,
    role    TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    meta    TEXT NOT NULL DEFAULT '{}',
    ts      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages (chat_id, ts);

CREATE TABLE IF NOT EXISTS facts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    predicate  TEXT NOT NULL,
    value      TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    source     TEXT NOT NULL DEFAULT 'explicit'
               CHECK (source IN ('explicit', 'extracted')),
    pinned     INTEGER NOT NULL DEFAULT 0,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE (chat_id, subject, predicate)
);
CREATE INDEX IF NOT EXISTS idx_facts_chat ON facts (chat_id);

CREATE TABLE IF NOT EXISTS learnings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    domain     TEXT NOT NULL DEFAULT 'general',
    lesson     TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'user',
    weight     REAL NOT NULL DEFAULT 1.0,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE (domain, lesson)
);
CREATE INDEX IF NOT EXISTS idx_learnings_updated ON learnings (updated_ts);

CREATE TABLE IF NOT EXISTS rollups (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    period     TEXT NOT NULL CHECK (period IN ('day', 'week', 'month')),
    key        TEXT NOT NULL,
    summary    TEXT NOT NULL,
    meta       TEXT NOT NULL DEFAULT '{}',
    created_ts REAL NOT NULL,
    UNIQUE (period, key)
);
"""

# Additive, idempotent column migration for `learnings`. Applied to fresh and
# existing DBs alike through one code path (_migrate) so the definition can
# never drift. Every column has a DEFAULT, so old rows stay valid and nothing
# is ever rewritten or dropped.
_LEARNING_COLUMNS = (
    # space-separated keyword tokens used for targeting/scoring
    ("tags", "TEXT NOT NULL DEFAULT ''"),
    # optional linked plugin / intent ("markets", "studio", …)
    ("plugin", "TEXT NOT NULL DEFAULT ''"),
    # 1 = always inject in full, bypassing relevance gating
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
)

# ---------------------------------------------------------------- tokenizing

# Deliberately tiny: recall must be explainable and free. Words that carry no
# topical signal are dropped so "keep the market brief short" and "how are the
# markets" overlap on {market, brief, short} ∩ {market}, not on {the, is}.
_STOP = frozenset("""
a an and are as at be been but by can cant do does doing done dont for from
get got had has have how i if in into is it its just like make me my no not
of on or our out over please put say see should so some than that the their
them then there these they this those to too us use used very was we were
what when where which who why will with would you your yours ymir
""".split())

_WORD = re.compile(r"[a-z0-9']+")


def tokenize(text: str) -> set[str]:
    """Lowercase content words of `text`, with a crude singular form.

    Both the query and the lesson go through this, so "briefs" matches
    "brief". Pure function, no state, ~microseconds — this is the whole
    reason recall needs no model call.
    """
    out: set[str] = set()
    for raw in _WORD.findall((text or "").lower()):
        w = raw.strip("'")
        if not w or w in _STOP:
            continue
        if len(w) < 3 and not w.isdigit():
            continue
        out.add(w)
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            out.add(w[:-1])
    return out


def derive_tags(lesson: str, domain: str = "", plugin: str = "", limit: int = 12) -> str:
    """Keyword tags for a lesson — the stored form of its topical signal."""
    toks = tokenize(f"{lesson} {domain} {plugin}")
    return " ".join(sorted(toks)[:limit])


# ------------------------------------------------------- correction capture

# Pillar 3's core rule: learn from EXTERNAL signals only. The user rejecting a
# result is such a signal; the model grading its own output is not (intrinsic
# self-correction degrades reasoning), so nothing here ever looks at Ymir's own
# opinion of a reply — only at the user's literal words, and only when they
# directly follow one of Ymir's replies.
#
# A false positive writes a wrong rule into every future prompt, so the rule is
# deliberately narrow: a rejection opener AND a corrective directive AND a
# recent assistant turn to reject. Anything ambiguous is ignored.

_CORRECTION_WINDOW_S = 900.0   # the reply being corrected must be < 15 min old
_CORRECTION_MAX_LEN = 240      # longer than this reads as a new task
_CORRECTION_MIN_LEN = 12       # shorter than this carries no rule

# Pure rejections — no instruction of their own, safe to strip from the lesson.
_REJECT_STRIP = re.compile(
    r"^\s*(?:no+|nope|nah|wrong|incorrect|negative"
    r"|that'?s (?:wrong|not right|not it|not what i (?:asked|wanted|meant))"
    r"|not (?:what i (?:asked|wanted|meant)|quite(?: right)?))"
    r"\b[\s,.:;!—–-]*",
    re.I,
)
# Rejections that ARE the instruction ("don't use tables"). Never stripped —
# removing the "don't" would invert the lesson.
_REJECT_KEEP = re.compile(r"^\s*(?:don'?t|do not|never|stop|quit)\b", re.I)
# The corrective half: the user telling Ymir what to do instead.
_DIRECTIVE = re.compile(
    r"\b(?:instead|next time|from now on|going forward|always|never"
    r"|should (?:be|have|say|use)|use \w+|do it (?:this|that) way"
    r"|i (?:want|wanted|asked for|said|meant)|make it|keep it|keep them"
    r"|stick to|prefer|shorter|longer)\b",
    re.I,
)


_CORRECTIONS_PHRASE = re.compile(
    r"^\s*(?:all\s+|every\s+|the\s+)?(?:auto[\s-]?captured\s+|captured\s+|auto\s+)?"
    r"corrections?\b\s*$",
    re.I,
)


def is_corrections_phrase(text: str) -> bool:
    """True for "corrections" / "all corrections" / "auto-captured corrections" —
    the escape hatch for wiping everything the correction capture wrote."""
    return bool(_CORRECTIONS_PHRASE.match(text or ""))


def detect_correction(text: str) -> str | None:
    """Return the durable lesson inside an explicit user correction, or None.

    Fires ONLY on "<rejection> … <directive>" — e.g. "no, use metric units
    instead", "don't open with a preamble". Deliberately ignores bare "no",
    "nope that's not it", any question, and anything long enough to read as a
    fresh instruction. Callers must additionally verify that the message is
    answering a recent assistant reply (see Memory._capture_correction).
    """
    t = (text or "").strip()
    if not t or len(t) > _CORRECTION_MAX_LEN:
        return None
    if "?" in t:
        return None  # a question is not a correction
    m = _REJECT_STRIP.match(t)
    if m:
        lesson = t[m.end():].strip()
    elif _REJECT_KEEP.match(t):
        lesson = t          # the rejection word carries the instruction
    else:
        return None
    lesson = lesson.strip(" \t\r\n.,;:!-—–")
    if len(lesson) < _CORRECTION_MIN_LEN:
        return None
    if not _DIRECTIVE.search(lesson):
        return None
    return lesson


class Memory:
    def __init__(self, path: Path | None = None, capture_corrections: bool = True):
        self._path = Path(path or DATA / "memory.db")
        # Data at rest: this DB holds the complete two-way message archive
        # plus extracted personal facts. Its directory is owner-only (0700)
        # and the DB file is created 0600 BEFORE sqlite can make it with
        # default (world-readable) permissions; SQLite's -wal/-shm sidecars
        # inherit the main file's mode. chmod also converges a pre-existing
        # file, so old installs tighten on first open.
        harden_private_dir(self._path.parent)
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        harden_private_file(self._path)
        self._capture_corrections = bool(capture_corrections)
        self._db = sqlite3.connect(self._path)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()
        self._migrate()

    # ------------------------------------------------------------- migration

    def _migrate(self) -> None:
        """Additive, idempotent schema upgrade — safe on the live WAL DB.

        Only ever ADDs columns (each with a DEFAULT) and backfills `tags` for
        rows that have none. No row is rewritten or deleted; `lesson` text is
        never touched. Running it twice is a no-op.
        """
        have = {r[1] for r in self._db.execute("PRAGMA table_info(learnings)")}
        added = []
        for name, decl in _LEARNING_COLUMNS:
            if name not in have:
                self._db.execute(f"ALTER TABLE learnings ADD COLUMN {name} {decl}")
                added.append(name)
        if added:
            self._db.commit()
            _log.info("memory migration %s", log.kv(table="learnings", added=",".join(added)))
        # Backfill keyword tags for pre-migration rows (tags='' only) so old
        # lessons are scoreable by the new recall path. Idempotent.
        rows = self._db.execute(
            "SELECT id, lesson, domain, plugin FROM learnings WHERE tags = ''"
        ).fetchall()
        n = 0
        for lid, lesson, domain, plugin in rows:
            tags = derive_tags(lesson or "", domain or "", plugin or "")
            if not tags:
                continue
            self._db.execute("UPDATE learnings SET tags=? WHERE id=?", (tags, lid))
            n += 1
        if n:
            self._db.commit()
            _log.info("memory migration %s", log.kv(backfilled_tags=n))

    def add(
        self,
        chat_id: str,
        role: str,
        content: str,
        source: str = "",
        meta: dict | None = None,
    ) -> None:
        # External-signal check BEFORE the insert, so the "previous turn" we
        # look at is the reply the user is reacting to.
        if role == "user" and self._capture_corrections:
            try:
                self._capture_correction(chat_id, content)
            except Exception:  # noqa: BLE001 — capture must never break logging a message
                _log.exception("correction capture failed")
        self._db.execute(
            "INSERT INTO messages (chat_id, source, role, content, meta, ts)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, source, role, content, json.dumps(meta or {}), time.time()),
        )
        self._db.commit()

    def _capture_correction(self, chat_id: str, content: str) -> str | None:
        """Turn "no, do it this way" into a durable lesson — external signal only.

        Requires all of: the message parses as a correction (see
        detect_correction), the immediately preceding turn in this chat is an
        ASSISTANT reply, and that reply is less than 15 minutes old. Ymir's own
        judgement of its output is never an input here.
        """
        lesson = detect_correction(content)
        if not lesson:
            return None
        prev = self._db.execute(
            "SELECT role, ts FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT 1",
            (chat_id,),
        ).fetchone()
        if not prev:
            return None
        role, ts = prev
        if role != "assistant":
            return None                       # nothing of Ymir's to correct
        if (time.time() - float(ts)) > _CORRECTION_WINDOW_S:
            return None                       # stale — treat as a new instruction
        if self.add_learning(lesson, domain="general", source="correction"):
            _log.info("captured correction %s",
                      log.kv(chat=str(chat_id)[:24], lesson=lesson[:80]))
            return lesson
        return None

    def history(self, chat_id: str, limit: int = 24) -> list[dict]:
        """Recent turns for a chat, oldest first, Anthropic-messages shaped."""
        rows = self._db.execute(
            "SELECT role, content FROM messages WHERE chat_id = ?"
            " ORDER BY ts DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        return [{"role": r, "content": c} for r, c in reversed(rows)]

    def recent_chats(self, limit: int = 10) -> list[dict]:
        rows = self._db.execute(
            "SELECT chat_id, source, MAX(ts) AS last, COUNT(*) AS n"
            " FROM messages GROUP BY chat_id ORDER BY last DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"chat_id": c, "source": s, "last_ts": t, "messages": n}
            for c, s, t, n in rows
        ]

    # ---------------------------------------------------------------- facts

    def upsert_fact(
        self,
        chat_id: str,
        subject: str,
        predicate: str,
        value: str,
        confidence: float = 1.0,
        source: str = "explicit",
        pinned: bool = False,
    ) -> bool:
        """Insert or update a durable fact for a chat.

        Keyed on (chat_id, subject, predicate). An existing explicit or pinned
        fact is never clobbered by an extracted one — the extractor may only
        touch facts that are themselves extracted-and-unpinned. Returns True if
        the row was written, False if the write was skipped.
        """
        subject = (subject or "").strip()
        predicate = (predicate or "").strip()
        value = (value or "").strip()
        if not (subject and predicate and value):
            return False
        source = source if source in ("explicit", "extracted") else "extracted"
        now = time.time()
        row = self._db.execute(
            "SELECT source, pinned FROM facts WHERE chat_id=? AND subject=? AND predicate=?",
            (chat_id, subject, predicate),
        ).fetchone()
        if row is not None:
            existing_source, existing_pinned = row
            # An extracted upsert must not overwrite a stronger (explicit or
            # pinned) fact.
            if source == "extracted" and (existing_source == "explicit" or existing_pinned):
                return False
            self._db.execute(
                "UPDATE facts SET value=?, confidence=?, source=?, pinned=?, updated_ts=?"
                " WHERE chat_id=? AND subject=? AND predicate=?",
                (value, confidence, source, int(pinned), now,
                 chat_id, subject, predicate),
            )
        else:
            self._db.execute(
                "INSERT INTO facts (chat_id, subject, predicate, value, confidence,"
                " source, pinned, created_ts, updated_ts)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, subject, predicate, value, confidence, source,
                 int(pinned), now, now),
            )
        self._db.commit()
        return True

    def facts(self, chat_id: str, limit: int = 200) -> list[dict]:
        """All facts for a chat: pinned first, then most recently updated."""
        rows = self._db.execute(
            "SELECT id, subject, predicate, value, confidence, source, pinned,"
            " created_ts, updated_ts FROM facts WHERE chat_id=?"
            " ORDER BY pinned DESC, updated_ts DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        cols = ("id", "subject", "predicate", "value", "confidence", "source",
                "pinned", "created_ts", "updated_ts")
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d["pinned"] = bool(d["pinned"])
            out.append(d)
        return out

    def forget_fact(
        self,
        chat_id: str,
        subject: str | None = None,
        predicate: str | None = None,
        fact_id: int | None = None,
    ) -> int:
        """Delete matching facts. By id, or by subject (+optional predicate).
        Returns the number of rows removed."""
        if fact_id is not None:
            cur = self._db.execute(
                "DELETE FROM facts WHERE chat_id=? AND id=?", (chat_id, fact_id)
            )
        elif subject and predicate:
            cur = self._db.execute(
                "DELETE FROM facts WHERE chat_id=? AND subject=? AND predicate=?",
                (chat_id, subject.strip(), predicate.strip()),
            )
        elif subject:
            cur = self._db.execute(
                "DELETE FROM facts WHERE chat_id=? AND subject=?",
                (chat_id, subject.strip()),
            )
        else:
            return 0
        self._db.commit()
        return cur.rowcount

    def render_facts(
        self,
        chat_id: str,
        max_chars: int = 2500,
        query: str = "",
        index_limit: int = 40,
        index_chars: int = 3000,
    ) -> str:
        """Compact text block of known facts for the system prompt. Empty if
        there are none.

        Pinned facts are EXEMPT from the budget: they are always injected in
        full, first — pinning is the guarantee. The rest are ordered by
        relevance to `query` (same cheap keyword scoring as recall) and then
        recency, and compete for `max_chars`.

        Facts that don't fit are not thrown away: they become one-line INDEX
        entries (`- #<id> <subject> <predicate> <value…>`, bounded by
        `index_limit`/`index_chars`), exactly like the learnings index, so the
        model knows the fact exists and can ask for its full value. Only what
        falls past the index is counted. Whole facts throughout — never a
        mid-line cut."""
        facts = self.facts(chat_id)
        if not facts:
            return ""
        qtok = tokenize(query)
        if qtok:
            for f in facts:
                ftok = tokenize(f"{f['subject']} {f['predicate']} {f['value']}")
                f["_score"] = len(qtok & ftok)
            facts.sort(key=lambda f: (bool(f["pinned"]), f["_score"], f["updated_ts"]),
                       reverse=True)

        def _line(f: dict) -> str:
            return f"- {f['subject']} {f['predicate']} {f['value']}"

        pinned = [f for f in facts if f["pinned"]]
        rest = [f for f in facts if not f["pinned"]]
        lines = [_line(f) for f in pinned]          # never budget-gated
        used = sum(len(x) + 1 for x in lines)
        kept: list[dict] = list(pinned)
        for f in rest:
            line = _line(f)
            if lines and used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
            kept.append(f)
        kept_ids = {f["id"] for f in kept}
        overflow = [f for f in facts if f["id"] not in kept_ids]
        idx_lines: list[str] = []
        idx_used = 0
        for f in overflow[:index_limit]:
            line = f"- #{f['id']} {self._summarize(_line(f)[2:])}"
            if idx_used + len(line) + 1 > index_chars:
                break
            idx_lines.append(line)
            idx_used += len(line) + 1
        dropped = len(overflow) - len(idx_lines)

        blocks = ["Known facts about the user (long-term memory):\n"
                  + "\n".join(lines)]
        if idx_lines:
            head = ("Other facts on file (index — one line each, long ones"
                    " abbreviated with …). They still hold; ask the user for"
                    " the full value if you need it:")
            body = "\n".join(idx_lines)
            if dropped > 0:
                body += f"\n- (+{dropped} older facts not listed)"
            blocks.append(head + "\n" + body)
        if overflow:
            _log.info("facts budget %s",
                      log.kv(chat=str(chat_id)[:24], shown=len(lines),
                             indexed=len(idx_lines), dropped=dropped))
        return "\n\n".join(blocks)

    # ---------------------------------------------------------------- rollups
    #
    # Self-similar conversation digests ("fractal memory"): a daily rollup
    # compresses one day's raw conversation, a weekly rollup compresses the
    # week's dailies, a monthly one the month's weeklies. Rows are written by
    # the rollups plugin (one brain call per rollup, never over raw history
    # above the daily level) and rendered into the system prompt next to
    # facts/learnings via Brain._with_facts.

    def add_rollup(self, period: str, key: str, summary: str,
                   meta: dict | None = None) -> bool:
        """Upsert one rollup. Keyed on (period, key) — e.g. ('day',
        '2026-07-29'), ('week', '2026-W31'), ('month', '2026-07') — so a
        re-run of the same period replaces, never duplicates."""
        period = (period or "").strip()
        key = (key or "").strip()
        summary = (summary or "").strip()
        if period not in ("day", "week", "month") or not key or not summary:
            return False
        now = time.time()
        self._db.execute(
            "INSERT INTO rollups (period, key, summary, meta, created_ts)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(period, key) DO UPDATE SET"
            " summary=excluded.summary, meta=excluded.meta,"
            " created_ts=excluded.created_ts",
            (period, key, summary, json.dumps(meta or {}), now),
        )
        self._db.commit()
        return True

    _ROLLUP_COLS = ("id", "period", "key", "summary", "meta", "created_ts")

    def _rollup_rows(self, sql_tail: str, args: tuple) -> list[dict]:
        rows = self._db.execute(
            "SELECT id, period, key, summary, meta, created_ts FROM rollups"
            + sql_tail, args
        ).fetchall()
        out = []
        for r in rows:
            d = dict(zip(self._ROLLUP_COLS, r))
            try:
                d["meta"] = json.loads(d["meta"]) if d["meta"] else {}
            except ValueError:
                d["meta"] = {}
            out.append(d)
        return out

    def rollup(self, period: str, key: str) -> dict | None:
        rows = self._rollup_rows(" WHERE period=? AND key=?", (period, key))
        return rows[0] if rows else None

    def rollups(self, period: str | None = None, limit: int = 60) -> list[dict]:
        """Stored rollups, newest key first (keys are lexicographically
        chronological within a period by construction)."""
        if period:
            return self._rollup_rows(
                " WHERE period=? ORDER BY key DESC LIMIT ?", (period, limit))
        return self._rollup_rows(
            " ORDER BY period, key DESC LIMIT ?", (limit,))

    def messages_between(self, start_ts: float, end_ts: float,
                         limit: int = 250) -> list[dict]:
        """Messages across ALL chats in [start_ts, end_ts), chronological.
        Bounded: past `limit` the OLDEST rows in the window are dropped (the
        newest conversation is what a daily digest is for)."""
        rows = self._db.execute(
            "SELECT chat_id, role, content, ts FROM messages"
            " WHERE ts >= ? AND ts < ? ORDER BY ts DESC LIMIT ?",
            (start_ts, end_ts, limit),
        ).fetchall()
        return [
            {"chat_id": c, "role": r, "content": t, "ts": ts}
            for c, r, t, ts in reversed(rows)
        ]

    def render_rollups(self, max_chars: int = 1500) -> str:
        """Compact digest block for the system prompt. Empty when none exist.

        Same budget discipline as render_facts: the most recent DAILY rollup
        is the pinned-equivalent — always injected in full, exempt from the
        budget (yesterday's thread is the guarantee). The most recent weekly
        and monthly, then older entries (newest first per period), compete
        for `max_chars` as WHOLE entries — anything that doesn't fit is
        dropped whole with a stated count, never a mid-line truncation."""
        days = self.rollups("day", limit=3)
        weeks = self.rollups("week", limit=2)
        months = self.rollups("month", limit=2)
        if not (days or weeks or months):
            return ""

        def _line(r: dict) -> str:
            return f"[{r['period']} {r['key']}] " + " ".join(r["summary"].split())

        pinned = days[:1]                     # latest daily: never budget-gated
        # interleave the levels newest-first: this week / this month first,
        # then the older tail of each level.
        rest: list[dict] = weeks[:1] + months[:1] + days[1:] + weeks[1:] + months[1:]
        lines = [_line(r) for r in pinned]
        used = sum(len(x) + 1 for x in lines)
        dropped = 0
        for r in rest:
            line = _line(r)
            if lines and used + len(line) + 1 > max_chars:
                dropped += 1
                continue
            lines.append(line)
            used += len(line) + 1
        if dropped:
            lines.append(f"(+{dropped} older digests not shown)")
            _log.info("rollups budget %s",
                      log.kv(shown=len(lines) - 1, dropped=dropped, chars=used))
        return ("Conversation digests (rolled-up memory: day < week < month):\n"
                + "\n".join(f"- {x}" for x in lines))

    # ---------------------------------------------------------------- learnings

    def add_learning(
        self,
        lesson: str,
        domain: str = "general",
        source: str = "user",
        tags: str = "",
        plugin: str = "",
        pinned: bool = False,
    ) -> bool:
        """Append a durable learning (external-signal-driven). Incremental: each
        lesson is its own row — never a wholesale rewrite (which the research
        shows erodes memory). Bumps updated_ts if the same lesson recurs.

        `tags` (keywords), `plugin` (linked plugin/intent) and `pinned` (always
        inject in full) are what make a lesson targetable by recall. Tags are
        derived from the lesson text when the caller doesn't supply them."""
        lesson = (lesson or "").strip()
        if not lesson:
            return False
        domain = (domain or "").strip() or "general"
        plugin = (plugin or "").strip().lower()
        tags = (tags or "").strip().lower() or derive_tags(lesson, domain, plugin)
        now = time.time()
        self._db.execute(
            "INSERT INTO learnings (domain, lesson, source, tags, plugin, pinned,"
            " created_ts, updated_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(domain, lesson) DO UPDATE SET"
            " updated_ts=excluded.updated_ts, weight=weight+0.5,"
            " tags=excluded.tags,"
            " plugin=CASE WHEN excluded.plugin != '' THEN excluded.plugin ELSE plugin END,"
            " pinned=CASE WHEN excluded.pinned = 1 THEN 1 ELSE pinned END",
            (domain, lesson, source, tags, plugin, int(pinned), now, now),
        )
        self._db.commit()
        return True

    _LEARNING_COLS = ("id", "domain", "lesson", "source", "weight", "tags",
                      "plugin", "pinned", "created_ts", "updated_ts")
    _LEARNING_SELECT = (
        "SELECT id, domain, lesson, source, weight, tags, plugin, pinned,"
        " created_ts, updated_ts FROM learnings"
    )

    def _learning_rows(self, sql_tail: str, args: tuple) -> list[dict]:
        rows = self._db.execute(self._LEARNING_SELECT + sql_tail, args).fetchall()
        out = []
        for r in rows:
            d = dict(zip(self._LEARNING_COLS, r))
            d["pinned"] = bool(d["pinned"])
            out.append(d)
        return out

    def learnings(
        self, limit: int = 50, domain: str | None = None, source: str | None = None
    ) -> list[dict]:
        where, args = [], []
        if domain:
            where.append("domain=?")
            args.append(domain)
        if source:
            where.append("source=?")
            args.append(source)
        tail = (" WHERE " + " AND ".join(where) if where else "")
        tail += " ORDER BY pinned DESC, updated_ts DESC LIMIT ?"
        args.append(limit)
        return self._learning_rows(tail, tuple(args))

    def forget_learning(self, needle: str = "", source: str | None = None) -> int:
        """Delete learnings whose lesson contains `needle` (case-insensitive),
        and/or that came from `source` (e.g. every auto-captured correction)."""
        needle = (needle or "").strip()
        if not needle and not source:
            return 0
        where, args = [], []
        if needle:
            where.append("lesson LIKE ?")
            args.append(f"%{needle}%")
        if source:
            where.append("source=?")
            args.append(source)
        cur = self._db.execute(
            "DELETE FROM learnings WHERE " + " AND ".join(where), tuple(args))
        self._db.commit()
        return cur.rowcount

    def pin_learning(self, needle: str, pinned: bool = True) -> int:
        """Pin/unpin matching lessons. Pinned lessons bypass relevance gating
        and are always injected in full."""
        needle = (needle or "").strip()
        if not needle:
            return 0
        cur = self._db.execute(
            "UPDATE learnings SET pinned=? WHERE lesson LIKE ?",
            (int(pinned), f"%{needle}%"))
        self._db.commit()
        return cur.rowcount

    # ------------------------------------------------------------ recall

    def select_learnings(
        self,
        query: str = "",
        intent: str = "",
        pool: int = 200,
        now: float | None = None,
    ) -> list[dict]:
        """Score every lesson against the current message. No LLM, no network.

        score = 2.0 × (distinct query/lesson keyword hits, capped at 5)
              + 1.0 × (distinct query/TAG hits, capped at 3)   ← explicit targeting
              + 3.0   if the routed intent equals the lesson's plugin/domain
              + 1.5   if the routed intent appears in the lesson's keywords
              + 0.5 × (weight − 1)                             ← reinforcement
              + ≤1.0  recency, decaying over ~30 days          ← TIEBREAK ONLY

        Recency can never outweigh a single keyword hit (1.0 < 2.0), so an old
        relevant lesson beats a new irrelevant one — the exact failure of the
        old recency-ordered renderer. `hits` counts real relevance signals;
        rows with hits == 0 are not "relevant", only indexable.
        Returns rows sorted pinned-first, then score, then recency.
        """
        now = time.time() if now is None else now
        rows = self._learning_rows(" ORDER BY updated_ts DESC LIMIT ?", (pool,))
        qtok = tokenize(query)
        it = (intent or "").strip().lower()
        for r in rows:
            tagtok = tokenize(r["tags"])
            ltok = tokenize(r["lesson"]) | tagtok | tokenize(r["domain"]) | tokenize(r["plugin"])
            kw = qtok & ltok
            tag_hits = qtok & tagtok
            hits = len(kw)
            score = 2.0 * min(len(kw), 5) + 1.0 * min(len(tag_hits), 3)
            if it:
                if it in (r["plugin"].lower(), r["domain"].lower()) and it != "general":
                    score += 3.0
                    hits += 1
                elif it in ltok:
                    score += 1.5
                    hits += 1
            score += 0.5 * max(0.0, float(r["weight"] or 1.0) - 1.0)
            age_days = max(0.0, (now - float(r["updated_ts"] or now)) / 86400.0)
            score += 1.0 / (1.0 + age_days / 30.0)
            r["score"] = round(score, 3)
            r["hits"] = hits
        rows.sort(key=lambda r: (r["pinned"], r["score"], r["updated_ts"]), reverse=True)
        return rows

    @staticmethod
    def _summarize(lesson: str, width: int = 90) -> str:
        one = " ".join((lesson or "").split())
        if len(one) <= width:
            return one
        return one[:width].rsplit(" ", 1)[0] + "…"

    def render_learnings(
        self,
        max_chars: int = 1200,
        query: str = "",
        intent: str = "",
        max_lessons: int = 10,
        index_limit: int = 40,
        index_chars: int = 900,
    ) -> str:
        """Relevance-gated block of learned guidance for the system prompt.

        Backward compatible: same name, `max_chars` still first and positional,
        still returns a plain string (empty when there are no lessons). What
        changed is *what* it returns —

        - PINNED lessons always get their FULL text, exempt from `max_chars`
          and `max_lessons`; lessons scored relevant to `query`/`intent` get
          their full text too, highest score first, until `max_chars`;
        - everything else becomes a one-line INDEX entry, so Ymir still knows
          the lesson exists instead of it vanishing;
        - overflow drops whole lessons by relevance and logs the cut. There is
          no mid-string "…(more)" truncation anywhere.

        With no query and no intent (a caller that can't say what the message
        is about) it degrades to the old behaviour: most recent first, full
        text, budget-capped by whole lessons.
        """
        rows = self.select_learnings(query=query, intent=intent)
        if not rows:
            return ""
        gated = bool((query or "").strip() or (intent or "").strip())
        if gated:
            picked = [r for r in rows if r["pinned"] or r["hits"] > 0]
        else:
            picked = list(rows)

        # Pinned lessons are EXEMPT: neither `max_chars` nor `max_lessons`
        # applies to them — pinning is the guarantee, not a sort hint.
        chosen: list[dict] = [r for r in picked if r["pinned"]]
        used = sum(len(f"- {' '.join(r['lesson'].split())}") + 1 for r in chosen)
        for r in [r for r in picked if not r["pinned"]][:max_lessons]:
            line = f"- {' '.join(r['lesson'].split())}"
            if chosen and used + len(line) + 1 > max_chars:
                break            # budget spent — the rest fall back to the index
            chosen.append(r)
            used += len(line) + 1

        chosen_ids = {r["id"] for r in chosen}
        rest = [r for r in rows if r["id"] not in chosen_ids]
        idx_lines: list[str] = []
        idx_used = 0
        for r in rest[:index_limit]:
            line = f"- #{r['id']} {self._summarize(r['lesson'])}"
            if idx_used + len(line) + 1 > index_chars:
                break
            idx_lines.append(line)
            idx_used += len(line) + 1

        dropped = len(rest) - len(idx_lines)
        _log.info(
            "recall %s",
            log.kv(gated=int(gated), candidates=len(rows), injected=len(chosen),
                   indexed=len(idx_lines), dropped=dropped, chars=used,
                   top=(chosen[0]["score"] if chosen else 0.0)),
        )

        blocks = []
        if chosen:
            blocks.append(
                "Things you've learned to do (apply these):\n"
                + "\n".join(f"- {' '.join(r['lesson'].split())}" for r in chosen)
            )
        if idx_lines:
            head = ("Other lessons on file (index — one-line summaries, long"
                    " ones abbreviated with …). They still stand; apply any that"
                    " fit, and ask the user for the full text if you need it:")
            body = "\n".join(idx_lines)
            if dropped > 0:
                body += f"\n- (+{dropped} older lessons not listed)"
            blocks.append(head + "\n" + body)
        return "\n\n".join(blocks)

    def stats(self) -> dict:
        (total,) = self._db.execute("SELECT COUNT(*) FROM messages").fetchone()
        (today,) = self._db.execute(
            "SELECT COUNT(*) FROM messages WHERE ts > ?", (time.time() - 86400,)
        ).fetchone()
        (facts,) = self._db.execute("SELECT COUNT(*) FROM facts").fetchone()
        (learnings,) = self._db.execute("SELECT COUNT(*) FROM learnings").fetchone()
        (pinned,) = self._db.execute(
            "SELECT COUNT(*) FROM learnings WHERE pinned = 1"
        ).fetchone()
        return {
            "total_messages": total,
            "last_24h": today,
            "facts": facts,
            "learnings": learnings,
            "pinned_learnings": pinned,
        }

    def backup_to(self, dest_path: Path | str) -> None:
        """Write a consistent snapshot of the live DB to dest_path.

        Uses SQLite's online-backup API (connection.backup) against a fresh
        connection at dest, so it is safe to call while the DB is in use and
        in WAL mode — never a raw file copy of a live WAL database. The
        destination is a single self-contained .db file (no -wal/-shm needed).
        """
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # A fresh temp file next to the destination, atomically moved into
        # place, so a reader never sees a half-written backup.
        tmp = dest.with_name(dest.name + ".tmp")
        if tmp.exists():
            tmp.unlink()
        # Open our OWN source + dest connections here so this is safe to call
        # from any thread (the scheduler runs it off the main loop). Reusing
        # self._db would raise "SQLite objects created in a thread can only be
        # used in that same thread". A fresh read connection to the same file
        # still gets a consistent WAL-mode snapshot via the online-backup API.
        src = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
            out.commit()
        finally:
            out.close()
            src.close()
        tmp.replace(dest)

    def close(self) -> None:
        self._db.close()
