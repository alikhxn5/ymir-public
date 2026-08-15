"""knowledge — offline reference search over the curated iCloud knowledge corpus.

The corpus is a directory of markdown files organized in subdirectory "packs"
(default: ~/Library/Mobile Documents/com~apple~CloudDocs/Ymir/Knowledge,
configurable). Each file carries frontmatter between `---` lines with keys
title, pack, tags (comma-separated), source, license, retrieved; the body is
the reference text. Files with broken frontmatter are SKIPPED with a warning,
never a crash — and a missing/empty corpus dir is a graceful "no corpus yet"
reply, never a discovery failure.

Index: SQLite in DATA/knowledge.db (per-machine, DISPOSABLE — never sync it).
When the runtime sqlite links FTS5 the table is a real FTS5 index and results
rank by bm25; otherwise the same columns land in a plain table and search
falls back to LIKE-style term scoring. The index rebuilds whenever the corpus
fingerprint (file count + newest mtime), the corpus dir, or the index mode
changed — plus on demand via "knowledge reindex" and on a best-effort
scheduled refresh every `reindex_hours`. Rebuilds write a temp db beside the
real one and os.replace() it in, so a crash can never leave a torn index.

Intents "know" / "lookup" / "fact" / "knowledge":
  - "<intent> <query>"       -> top 5 hits, "title (pack) — snippet — source"
  - "knowledge reindex"      -> force a rebuild, reply with counts
  - "knowledge stats"        -> file/pack counts + index mode

ZERO LLM calls, zero network — pure stdlib + sqlite3, no Max-quota spend.

config.json extras block ("knowledge"):
    "knowledge": {
        "enabled": true,
        "corpus_dir": "~/Library/Mobile Documents/com~apple~CloudDocs/Ymir/Knowledge",
        "reindex_hours": 24
    }
`enabled` gates only the scheduled refresh job; lookups themselves are free
and always answered (a missing block still routes and still replies).
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .. import log
from ..config import DATA
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.knowledge")

#: Per-machine index location. Module-level so tests can redirect it.
KNOWLEDGE_DB = DATA / "knowledge.db"

DEFAULT_CORPUS_DIR = "~/Library/Mobile Documents/com~apple~CloudDocs/Ymir/Knowledge"
DEFAULT_REINDEX_HOURS = 24.0

TOP_K = 5
SNIPPET_LEN = 160

NO_CORPUS_MSG = (
    "No corpus yet — drop markdown packs into the knowledge corpus dir "
    "and say 'knowledge reindex'."
)

_INDEX_LOCK = threading.Lock()

# --------------------------------------------------------------------------- #
# FTS5 detection
# --------------------------------------------------------------------------- #

_fts5_cache: bool | None = None  # tests reset this to None


def _fts5_available() -> bool:
    """Whether the runtime sqlite can create FTS5 tables. Probed once."""
    global _fts5_cache
    if _fts5_cache is None:
        try:
            con = sqlite3.connect(":memory:")
            try:
                con.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
                _fts5_cache = True
            finally:
                con.close()
        except sqlite3.Error:
            _fts5_cache = False
    return _fts5_cache


# --------------------------------------------------------------------------- #
# corpus scanning + frontmatter
# --------------------------------------------------------------------------- #

def _corpus_root(cfg: dict[str, Any]) -> Path:
    raw = str(cfg.get("corpus_dir") or DEFAULT_CORPUS_DIR)
    return Path(os.path.expanduser(raw))


def _corpus_files(root: Path) -> list[Path]:
    """Every .md file under the corpus root, sorted for stable fingerprints."""
    try:
        if not root.is_dir():
            return []
        return sorted(p for p in root.rglob("*.md") if p.is_file())
    except OSError as e:
        _log.warning("knowledge corpus scan failed: %s", e)
        return []


def _parse_doc(path: Path, root: Path) -> dict[str, str] | None:
    """One corpus file -> doc dict, or None (with a warning) when broken.

    Broken means: unreadable, no leading `---` frontmatter fence, no closing
    fence, or no `title` key. The pack falls back to the file's subdirectory
    name when frontmatter omits it (the corpus layout IS packs).
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        _log.warning("knowledge: unreadable %s (%s) — skipped", path.name, e)
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        _log.warning("knowledge: %s has no frontmatter — skipped", path.name)
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        _log.warning("knowledge: %s frontmatter never closes — skipped", path.name)
        return None
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        key, sep, val = line.partition(":")
        if sep:
            meta[key.strip().lower()] = val.strip()
    title = meta.get("title", "")
    if not title:
        _log.warning("knowledge: %s has no title — skipped", path.name)
        return None
    try:
        rel_pack = path.parent.relative_to(root)
        fallback_pack = rel_pack.parts[0] if rel_pack.parts else ""
    except ValueError:
        fallback_pack = path.parent.name
    return {
        "title": title,
        "pack": meta.get("pack") or fallback_pack or "misc",
        "tags": meta.get("tags", ""),
        "source": meta.get("source", ""),
        "license": meta.get("license", ""),
        "retrieved": meta.get("retrieved", ""),
        "body": "\n".join(lines[end + 1:]).strip(),
        "path": str(path),
    }


def _fingerprint(files: list[Path]) -> str:
    """Cheap staleness stamp: file count + newest mtime."""
    if not files:
        return "empty"
    newest = 0.0
    for p in files:
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            continue
    return f"{len(files)}:{newest:.6f}"


# --------------------------------------------------------------------------- #
# index build + freshness
# --------------------------------------------------------------------------- #

def _index_meta() -> dict[str, str]:
    """The stored meta table, or {} when the index is missing/corrupt."""
    if not KNOWLEDGE_DB.exists():
        return {}
    try:
        con = sqlite3.connect(str(KNOWLEDGE_DB))
        try:
            return dict(con.execute("SELECT key, value FROM meta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return {}


def _build_index(root: Path, use_fts: bool) -> dict[str, str]:
    """Rebuild DATA/knowledge.db from the corpus. Temp file + os.replace."""
    files = _corpus_files(root)
    docs, skipped = [], 0
    for p in files:
        d = _parse_doc(p, root)
        if d is None:
            skipped += 1
        else:
            docs.append(d)
    KNOWLEDGE_DB.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(KNOWLEDGE_DB.parent), prefix=".knowledge.", suffix=".db")
    os.close(fd)
    try:
        con = sqlite3.connect(tmp)
        try:
            if use_fts:
                con.execute(
                    "CREATE VIRTUAL TABLE docs USING "
                    "fts5(title, pack, tags, body, path UNINDEXED)")
            else:
                con.execute(
                    "CREATE TABLE docs "
                    "(title TEXT, pack TEXT, tags TEXT, body TEXT, path TEXT)")
            # Frontmatter that never needs full-text matching rides beside the
            # index, keyed by path — it feeds the "— source" tail of each hit.
            con.execute(
                "CREATE TABLE docmeta (path TEXT PRIMARY KEY, source TEXT,"
                " license TEXT, retrieved TEXT)")
            con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            con.executemany(
                "INSERT INTO docs (title, pack, tags, body, path)"
                " VALUES (?,?,?,?,?)",
                [(d["title"], d["pack"], d["tags"], d["body"], d["path"])
                 for d in docs])
            con.executemany(
                "INSERT INTO docmeta (path, source, license, retrieved)"
                " VALUES (?,?,?,?)",
                [(d["path"], d["source"], d["license"], d["retrieved"])
                 for d in docs])
            packs = len({d["pack"] for d in docs})
            con.executemany(
                "INSERT INTO meta (key, value) VALUES (?,?)",
                [("mode", "fts5" if use_fts else "like"),
                 ("fingerprint", _fingerprint(files)),
                 ("corpus_dir", str(root)),
                 ("built_ts", f"{time.time():.0f}"),
                 ("docs", str(len(docs))),
                 ("packs", str(packs)),
                 ("skipped", str(skipped))])
            con.commit()
        finally:
            con.close()
        os.replace(tmp, str(KNOWLEDGE_DB))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    _log.info("knowledge index rebuilt %s",
              log.kv(docs=len(docs), skipped=skipped,
                     mode="fts5" if use_fts else "like"))
    return _index_meta()


def _ensure_index(root: Path, force: bool = False) -> dict[str, str]:
    """Rebuild when stale (corpus newer / moved / mode changed) or forced."""
    with _INDEX_LOCK:
        use_fts = bool(_fts5_available())
        if not force:
            meta = _index_meta()
            if (meta.get("corpus_dir") == str(root)
                    and meta.get("mode") == ("fts5" if use_fts else "like")
                    and meta.get("fingerprint") == _fingerprint(_corpus_files(root))):
                return meta
        return _build_index(root, use_fts)


# --------------------------------------------------------------------------- #
# search
# --------------------------------------------------------------------------- #

def _terms(query: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9]+", query.lower())


def _snippet(body: str, terms: list[str]) -> str:
    """~160 chars of body centered on the first term hit, whitespace-flattened."""
    flat = re.sub(r"\s+", " ", body).strip()
    if not flat:
        return "(no body)"
    low = flat.lower()
    start = 0
    for t in terms:
        pos = low.find(t)
        if pos >= 0:
            start = max(0, pos - SNIPPET_LEN // 4)
            break
    end = start + SNIPPET_LEN
    out = flat[start:end].strip()
    if start > 0:
        out = "…" + out
    if end < len(flat):
        out += "…"
    return out


def _search(root: Path, query: str) -> list[dict[str, str]]:
    """Top-K hits from the (fresh) index. FTS5+bm25 when available, else LIKE."""
    _ensure_index(root)
    terms = _terms(query)
    if not terms:
        return []
    try:
        con = sqlite3.connect(str(KNOWLEDGE_DB))
    except sqlite3.Error as e:
        _log.warning("knowledge index unreadable: %s", e)
        return []
    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("mode") == "fts5":
            rows = _search_fts(con, terms)
        else:
            rows = _search_like(con, terms)
        hits = []
        for title, pack, _tags, body, path in rows[:TOP_K]:
            src = con.execute(
                "SELECT source FROM docmeta WHERE path = ?", (path,)).fetchone()
            hits.append({
                "title": title, "pack": pack, "path": path,
                "snippet": _snippet(body, terms),
                "source": (src[0] if src else "") or "",
            })
        return hits
    except sqlite3.Error as e:
        _log.warning("knowledge search failed: %s", e)
        return []
    finally:
        con.close()


def _search_fts(con: sqlite3.Connection, terms: list[str]) -> list[tuple]:
    """bm25-ranked FTS5 match: all terms first, any term as the fallback."""
    sel = ("SELECT title, pack, tags, body, path FROM docs"
           " WHERE docs MATCH ? ORDER BY bm25(docs) LIMIT ?")
    quoted = [f'"{t}"' for t in terms]  # quoting disarms FTS query syntax
    rows = con.execute(sel, (" ".join(quoted), TOP_K)).fetchall()
    if not rows and len(quoted) > 1:
        rows = con.execute(sel, (" OR ".join(quoted), TOP_K)).fetchall()
    return rows


def _search_like(con: sqlite3.Connection, terms: list[str]) -> list[tuple]:
    """Fallback scoring without FTS5: weighted term counts, title > tags > body."""
    scored = []
    for row in con.execute("SELECT title, pack, tags, body, path FROM docs"):
        title, _pack, tags, body, _path = row
        score = 0
        lt, lg, lb = title.lower(), tags.lower(), body.lower()
        for t in terms:
            score += 5 * lt.count(t) + 3 * lg.count(t) + lb.count(t)
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda s: -s[0])
    return [row for _score, row in scored]


def format_hit(hit: dict[str, str]) -> str:
    line = f"{hit['title']} ({hit['pack']}) — {hit['snippet']}"
    if hit.get("source"):
        line += f" — {hit['source']}"
    return line


def _stats_text(meta: dict[str, str]) -> str:
    return (f"Knowledge index: {meta.get('docs', '0')} docs across "
            f"{meta.get('packs', '0')} packs "
            f"({meta.get('mode', '?')} index, {meta.get('skipped', '0')} skipped).")


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

_INTENT_PREFIX = re.compile(
    r"^(?:knowledge|know|look\s*up|lookup|fact)\b[:,]?\s*", re.IGNORECASE)


class KnowledgePlugin(Plugin):
    name = "knowledge"
    intents = ("know", "lookup", "fact", "knowledge")
    description = (
        "Offline reference lookup over the curated local knowledge corpus "
        "(markdown packs, indexed with SQLite): answers 'look up X' / factual "
        "reference questions from indexed notes with their sources; "
        "'knowledge reindex' rebuilds the index, 'knowledge stats' shows "
        "corpus counts. Local files only — no web, no LLM."
    )
    timeout = 60.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `know`, `fact` and `knowledge` are pure aliases of
        # `lookup`: handle() strips whichever of them prefixed the message and
        # then does the same corpus search, and the reindex/stats branches key
        # off the words "reindex"/"stats", not off the intent. All three stay in
        # `intents` and stay dispatchable.
        return [{"intent": "lookup", "description": self.description}]

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()
        low = text.lower()
        cfg = ctx.extras.get("knowledge")
        cfg = cfg if isinstance(cfg, dict) else {}
        root = _corpus_root(cfg)

        has_corpus = await ctx.tasks.run_sync(lambda: bool(_corpus_files(root)))
        if not has_corpus:
            return Reply(text=NO_CORPUS_MSG)

        if re.search(r"\breindex\b", low):
            meta = await ctx.tasks.run_sync(_ensure_index, root, True)
            return Reply(text="Reindexed. " + _stats_text(meta))

        if re.search(r"\bstats\b", low):
            meta = await ctx.tasks.run_sync(_ensure_index, root)
            return Reply(text=_stats_text(meta))

        query = _INTENT_PREFIX.sub("", text).strip()
        if not query:
            return Reply(text=(
                "Ask me a reference question: 'lookup <topic>' searches the "
                "knowledge corpus; 'knowledge stats' / 'knowledge reindex' "
                "manage the index."))

        hits = await ctx.tasks.run_sync(_search, root, query)
        if not hits:
            return Reply(text=f"No matches for '{query}' in the knowledge corpus.")
        lines = [f"Top hits for '{query}':"]
        lines += [f"{i}. {format_hit(h)}" for i, h in enumerate(hits, 1)]
        return Reply(text="\n".join(lines))

    # -- scheduled refresh ---------------------------------------------------

    async def startup(self, ctx: Context) -> None:
        cfg = ctx.extras.get("knowledge")
        cfg = cfg if isinstance(cfg, dict) else {}
        if not cfg.get("enabled"):  # missing block == no background job
            _log.info("knowledge disabled - refresh job not registered")
            return
        if ctx.scheduler is None:
            _log.info("knowledge: no scheduler - refresh job not registered")
            return
        try:
            hours = float(cfg.get("reindex_hours", DEFAULT_REINDEX_HOURS))
            if hours <= 0:
                hours = DEFAULT_REINDEX_HOURS
        except (TypeError, ValueError):
            hours = DEFAULT_REINDEX_HOURS
        root = _corpus_root(cfg)

        async def _refresh() -> None:
            try:
                if not await ctx.tasks.run_sync(lambda: bool(_corpus_files(root))):
                    return  # no corpus yet — nothing to index, never an error
                await ctx.tasks.run_sync(_ensure_index, root)
            except Exception as e:  # noqa: BLE001 - refresh must never crash the loop
                _log.warning("knowledge refresh failed: %s", e)

        ctx.scheduler.register("knowledge_reindex", _refresh, every_hours=hours)
        _log.info("knowledge refresh registered %s",
                  log.kv(every_hours=hours, corpus=str(root)))
