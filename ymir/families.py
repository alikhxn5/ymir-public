"""Fractal catalog routing — the family table and the grouped prompt renderer.

Spec: docs/superpowers/specs/2026-07-28-fractal-routing-design.md (approved).

WHY
---
`Brain.route` used to show the model a flat list of ~113 `intent: description`
lines and ask for one answer. A 113-way discrimination is hard: many lines
sound alike, and a misroute is the visible failure. This module restructures
the SAME single routing prompt into a two-level menu — 8 families, each
rendered exactly like an intent (`name — one-line description`), with member
intents nested under them in the same shape. One choice among 8, then one
among ~15, instead of one among 113.

WHAT THIS IS NOT
----------------
Not a second routing call. The invariant that every message pays exactly ONE
Claude call is load-bearing (each `claude -p` is 60-90s of Max quota); this
table only changes how the one prompt is TYPED OUT. The output contract is
unchanged — the model still returns a single leaf intent from the same enum,
and an unknown answer (including a family name) still falls back to `chat`
exactly as before. `Dispatcher`, skills selection, the shadow logger and all
plugins are untouched.

THE PARTITION RULE (enforced by tests/test_families.py)
-------------------------------------------------------
Every intent returned by plugin discovery appears in exactly ONE family — no
orphans, no duplicates, no stale entries. Same failure mode and cure as
`tests/test_capabilities.py`: add a new plugin without assigning its intents
here and the suite fails loudly, telling you to add them to this table.

`chat` stays OUTSIDE the tree as the root fallback, exactly as today.

ERROR HANDLING (config must never break boot)
---------------------------------------------
* Table missing/malformed → `render_catalog` falls back to the flat
  rendering, byte-identical to the pre-fractal prompt.
* Intent in no family at runtime (impossible past the partition test) →
  appended under a visible `misc` section + a warning log; still routable,
  never dropped.
* Everything here is total: no function in this module raises into a caller.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import log

_log = log.get("families")

#: The root fallback. Never a member of any family — it is what the router
#: answers when no family fits, so nesting it under one would be a lie.
CHAT_INTENT = "chat"

#: The visible bucket an unassigned intent lands in at runtime. A rendering
#: crutch, not a family: the partition test keeps it empty in practice.
MISC_FAMILY = "misc"
MISC_DESCRIPTION = "unassigned intents (add them to ymir/families.py)"


@dataclass(frozen=True)
class Family:
    """One routing family: a one-liner in the same shape as an intent line."""

    description: str
    intents: tuple[str, ...]


#: The table. One reviewable module in the style of `capabilities.MANIFEST`:
#: keyed by family name, each family a one-liner plus its member intents.
#: Membership notes vs the spec's draft cut (final membership settled at
#: implementation, as the spec allows):
#:   * `watchlist` is the MOVIE/ARTIST watch lane of plugins/watchlist.py —
#:     it lives in `media`. The same plugin's stock lane is the separate
#:     `watchticker` intent under `finances`: a ticker-watch message picks
#:     the finances family first, so the add lane must have a leaf there.
#:   * `measure` is code-quality analysis of a repo — `builder`, not `media`.
#:   * `weeklypost` drafts the LinkedIn ship-log — `business`, not `world`.
#:   * the draft's `money` family is named `finances` here: `money` is a live
#:     intent (plugins/ledger.py) and a family may never shadow a leaf.
#:   * `meds` and `gates` (newer than the draft) join `life_admin`.
FAMILIES: dict[str, Family] = {
    "life_admin": Family(
        description="your day: schedule, mail, memory, notes, habits, health, meds",
        intents=(
            "morningbrief",
            "lifeplan",
            "chief", "plan", "focus", "situation", "priorities",
            "health", "reading", "habit",
            "inbox_triage", "email_draft", "calendar",
            "icloud",
            "memory_write", "memory_rollups",
            "learn", "teach", "learnings",
            "know", "lookup", "fact", "knowledge",
            "proactive",
            "meds", "medication", "dose",
            "gates",
            "almanac", "holidays",
        ),
    ),
    "school": Family(
        description="Belmont coursework and research",
        intents=(
            "canvas",
            "assignment", "coursework", "homework",
            "litreview",
            "school_breaks",
        ),
    ),
    "finances": Family(
        description="markets, trading signals, personal finance",
        intents=(
            "markets", "stocks", "movers", "crypto", "forex",
            "mlsignals", "backtest", "insiders", "value", "wsb", "congress",
            "watchticker",
            "finance",
            "money",
        ),
    ),
    "business": Family(
        description="commerce ops, growth, content, career",
        intents=(
            "billys", "clover", "possales",
            "commerce", "ledger", "storeops",
            "profit", "sourcing", "csuite",
            "fba", "dropshipping", "reselling", "marketing",
            "shopify", "shopify_write",
            "seo", "youtube", "tiktok", "algorithm",
            "igrowth", "reelideas", "carreels", "shootspots", "reelplan",
            "instagram", "igstats", "iginsights",
            "career", "jobsearch", "linkedin", "resume",
            "garage",
            # the family's used-car lot: inventory, days on lot, gross
            "dealership", "inventory", "carsales",
            "reviews",
            "weeklypost",
        ),
    ),
    "media": Family(
        description="music, beats, video, movies, files",
        intents=(
            "music", "rip", "soundcloud_sync",
            "produce", "beat", "master",
            "beatedit", "editonbeat", "cutsheet", "onbeat",
            "convert",
            "movie", "watchlist",
        ),
    ),
    "builder": Family(
        description="coding, sites, apps, agents, this Mac",
        intents=(
            "devjob", "website",
            "appfactory", "buildapp", "makeapp", "recreate",
            "architect",
            "orchestrate", "deepdive", "swarm", "showplan",
            "ps", "spawn", "killagent", "agentlog", "resumeagent",
            "device",
            "nightshift",
            "measure",
        ),
    ),
    "world": Family(
        description="news and the wider world",
        intents=("worldbrief", "kinbrief"),
    ),
    "ymir_self": Family(
        description="Ymir's own status, skills, updates",
        intents=(
            "help", "status", "prefs",
            "health_self", "selfcheck", "diagnostics",
            "selfupdate", "update_check",
            "skillctl", "skills",
            "routing_report",
            # the owner's view of the guest chatbox Ymir itself hosts
            "guests", "guestlog", "guestusage",
        ),
    ),
}

#: The extra routing instruction that rides with a GROUPED catalog. Shared so
#: `Brain._route_cc`, `Brain._route_claude` and `local._prompt` say the same
#: thing — if the tiers saw different prompts, a shadow disagreement would be
#: about the prompts, not the models.
GROUPED_HINT = (
    " The catalog is grouped into families (lines starting with ■). Choose in"
    " two steps: first the family that fits the message, then the single best"
    " intent inside it. Answer with an INTENT name only, never a family name."
)


# --------------------------------------------------------------------- lookup


def _table_ok(table) -> bool:
    """Is a family table well-formed enough to render from? Total."""
    try:
        if not isinstance(table, dict) or not table:
            return False
        for name, fam in table.items():
            if not isinstance(name, str) or not name:
                return False
            desc = getattr(fam, "description", None)
            intents = getattr(fam, "intents", None)
            if not isinstance(desc, str):
                return False
            if not isinstance(intents, (tuple, list)):
                return False
            if not all(isinstance(i, str) and i for i in intents):
                return False
        return True
    except Exception:  # noqa: BLE001 — total by contract
        return False


def family_of(intent: str, table: dict | None = None) -> str | None:
    """Which family an intent belongs to, or None (chat / unknown). Total."""
    try:
        t = FAMILIES if table is None else table
        if not _table_ok(t):
            return None
        for name, fam in t.items():
            if intent in fam.intents:
                return name
        return None
    except Exception:  # noqa: BLE001
        return None


def partition_problems(intents, table: dict | None = None) -> dict:
    """How a set of discovered intents disagrees with the table.

    Returns {"unassigned": [...], "duplicates": [...], "stale": [...]}:
      * unassigned — discovered intents (chat excluded) in no family;
      * duplicates — intents claimed by more than one family;
      * stale      — table intents that discovery no longer produces.
    All three empty == the table partitions the catalog. Total, never raises.
    """
    out = {"unassigned": [], "duplicates": [], "stale": []}
    try:
        t = FAMILIES if table is None else table
        if not _table_ok(t):
            out["unassigned"] = sorted(
                {i for i in intents if i and i != CHAT_INTENT})
            return out
        seen: dict[str, str] = {}
        for name, fam in t.items():
            for i in fam.intents:
                if i in seen:
                    out["duplicates"].append(i)
                else:
                    seen[i] = name
        live = {i for i in intents if i}
        out["unassigned"] = sorted(
            i for i in live if i != CHAT_INTENT and i not in seen)
        out["stale"] = sorted(i for i in seen if i not in live)
        out["duplicates"] = sorted(set(out["duplicates"]))
    except Exception:  # noqa: BLE001
        pass
    return out


# ------------------------------------------------------------------ rendering


def render_flat(catalog: list[dict]) -> str:
    """The pre-fractal flat rendering — the fallback, byte-identical to what
    `Brain._route_cc` always built. Total: a malformed entry renders empty
    fields rather than raising."""
    try:
        return "\n".join(
            f"- {c.get('intent', '')}: {c.get('description', '')}"
            for c in catalog
        )
    except Exception:  # noqa: BLE001
        return ""


def render_catalog(catalog: list[dict], table: dict | None = None) -> str:
    """The grouped two-level rendering, with the flat list as its fallback.

        ■ finances — markets, trading signals, personal finance
          - markets: full market brief ...
          - watchlist: ...
        ■ media — music, beats, video, movies, files
          - beatedit: ...
        - chat: general chat ... (root fallback, outside the tree)

    Contract (all total, never raises):
      * table missing/malformed → flat rendering (today's prompt exactly);
      * a catalog intent in no family → visible `misc` section + warning log,
        still routable, never dropped;
      * families with no live member render nothing (no empty headers);
      * if NO family matches the catalog at all, grouping adds only noise —
        flat rendering again.
    """
    try:
        t = FAMILIES if table is None else table
        if not _table_ok(t):
            _log.warning("family table missing/malformed — flat catalog fallback")
            return render_flat(catalog)

        # catalog order is preserved WITHIN a family; family order is the
        # table's. dict, not set: an intent renders once even if a plugin
        # ever double-lists it.
        desc: dict[str, str] = {}
        for c in catalog:
            i = str(c.get("intent", "") or "")
            if i and i not in desc:
                desc[i] = str(c.get("description", "") or "")

        claimed: set[str] = set()
        sections: list[str] = []
        for name, fam in t.items():
            members = [i for i in fam.intents if i in desc]
            claimed.update(i for i in fam.intents)
            if not members:
                continue
            lines = [f"■ {name} — {fam.description}"]
            lines += [f"  - {i}: {desc[i]}" for i in members]
            sections.append("\n".join(lines))

        if not sections:
            _log.warning("family table matches no catalog intent — flat fallback")
            return render_flat(catalog)

        orphans = [i for i in desc
                   if i not in claimed and i != CHAT_INTENT]
        if orphans:
            _log.warning(
                "intent(s) in no family — rendered under 'misc'; add them to"
                " ymir/families.py: %s", ", ".join(orphans))
            lines = [f"■ {MISC_FAMILY} — {MISC_DESCRIPTION}"]
            lines += [f"  - {i}: {desc[i]}" for i in orphans]
            sections.append("\n".join(lines))

        if CHAT_INTENT in desc:
            sections.append(f"- {CHAT_INTENT}: {desc[CHAT_INTENT]}")
        return "\n".join(sections)
    except Exception as e:  # noqa: BLE001 — rendering must never break routing
        _log.error("grouped catalog rendering failed (%s) — flat fallback", e)
        return render_flat(catalog)


def catalog_hint(lines: str) -> str:
    """The two-step instruction — only when the rendering really is grouped.

    Keyed off the rendered text, not off intent: when `render_catalog` fell
    back to the flat list, telling the model about families it cannot see
    would be worse than saying nothing."""
    try:
        return GROUPED_HINT if "■ " in (lines or "") else ""
    except Exception:  # noqa: BLE001
        return ""
