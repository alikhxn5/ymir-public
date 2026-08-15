"""catalog_help — the user-facing answer to "what can you do", generated.

WHY THIS EXISTS
---------------
Ymir discovers 67 plugins and 134 intents at boot, and until this module
landed the only thing that ever told the owner about any of them was a frozen
paragraph in `plugins/meta.py` that named seven and was last edited on
2026-07-16. The cost was measured: 54 of the discovered plugins had never been
routed to once, and about two thirds of every message fell through to `chat`.
A menu nobody maintains is a menu that lies, so this one is built from the
same catalog the ROUTER sees (`Dispatcher.catalog`), grouped by the same
partition the routing prompt uses (`ymir/families.py`). Ship a plugin and the
help text changes by itself, with no second place to remember to edit.

THREE RENDERINGS, ONE SOURCE
----------------------------
  * `help_text`  the bare "help" answer: every family with a couple of
    examples each. Deliberately NOT the 134 line dump, which is the wall of
    text that made the old help useless in the first place.
  * `search`     "help canvas", "help money": a substring filter over intent
    names and descriptions, so the long tail is reachable without ever
    printing all of it.
  * `capability_summary`  the compact family-level block that rides into the
    chat plugin's system prompt, so the catch-all can point at the handler
    that already exists instead of answering as a generic assistant.

EXAMPLES ARE QUOTED FROM THE CATALOG, NEVER INVENTED
----------------------------------------------------
A plugin's `description` is written for the routing model, and most of them
already carry the exact phrasing a person would type ("triage my inbox",
"value check NVDA"). `_quoted_phrase` lifts the first such phrase out of the
LIVE description; when a description has none, the example falls back to the
intent name, which is itself something you can text. No copy about a
capability is written here, so nothing can be advertised that the running
system does not actually have.

BUDGET (the chat injection)
---------------------------
`capability_summary` rides on EVERY message that lands in chat, so it is
bounded exactly the way `skills.index_block` is bounded: one line per family,
each line clipped, whole block capped at `SUMMARY_MAX_CHARS`. A catalog that
grows to 500 intents injects the same number of characters as today's, which
is the whole point of summarizing at family level rather than listing intents.

Everything here is total. A malformed catalog entry, a broken family table or
a plugin with a strange description costs some of the menu, never an exception
into the plugin that asked for it.
"""

from __future__ import annotations

import re

from . import families, log

_log = log.get("catalog_help")

# ---- bare help ------------------------------------------------------------
MAX_EXAMPLES = 2          # example lines per family: a taste, not a dump
MAX_MATCHES = 10          # results shown for "help <word>" before "+N more"
MAX_DESC_CHARS = 96       # description chars kept on a search result line

# ---- the chat-prompt summary (hard budget, see the module docstring) ------
SUMMARY_MAX_CHARS = 1200  # the whole injected block can never exceed this
SUMMARY_MAX_LINE = 150    # per-family line cap, so one long family can't eat it
SUMMARY_INTENTS = 3       # intent names named per family before "+N more"
SUMMARY_DESC_CHARS = 44   # family description chars kept in the summary

#: Display names for the routing families. The table in `ymir/families.py` is
#: keyed for the ROUTER (short, lowercase, underscored) and "life_admin" is not
#: what anybody calls their own day, so the human menu gets human titles here.
#: A family with no entry falls back to its own key, which means a family added
#: to the routing table shows up in help immediately instead of waiting for
#: someone to remember this dict.
_TITLES = {
    "life_admin": "Your day",
    "school": "School",
    "finances": "Money and markets",
    "business": "Business",
    "media": "Music, video and files",
    "builder": "Building things",
    "world": "The world",
    "ymir_self": "Ymir itself",
}

#: What the `misc` bucket is called in front of a person. `families.MISC_*` is
#: written for whoever has to fix the partition ("add them to ymir/families.py")
#: and that is not a sentence the owner should ever read in a help menu. The
#: bucket is normally empty (tests/test_families.py keeps it that way), but a
#: brand new plugin is unfiled for as long as it takes to assign its intents,
#: and during that window the capability must still be visible.
_MISC_TITLE = "Just added"
_MISC_LABEL = "new, not filed into an area yet"

_INTRO = ("I'm Ymir. Here's every area I handle, with a couple of things you"
          " can text me for each.")
_OUTRO = ('Say "help <word>" to search inside all of it, like "help canvas" or'
          ' "help money". Anything with no handler I just answer myself.')

_SUMMARY_HEAD = (
    "WHAT YMIR ALREADY HAS A HANDLER FOR (generated from the live plugin"
    " catalog, grouped by area). If the user is asking for something on this"
    " list, tell them the words to text so the real handler runs, and do not"
    " claim you did it yourself. Never offer anything that is not listed here:"
)

#: A quoted phrase inside a description. Two things here are load-bearing.
#: Each quote style closes with its OWN mark, so a double-quoted example may
#: contain the apostrophe it needs ("what's due") without being cut short. And
#: a quote must have a non-letter on both sides, because without that guard an
#: apostrophe in "the user's Mac" opens a quote that the next apostrophe
#: closes, and the menu ends up showing a sentence fragment as if it were a
#: command someone could text.
_QUOTED_RE = re.compile(
    r"(?<![A-Za-z])(?:"
    r"\"([^\"\n]{3,60})\"|“([^”\n]{3,60})”"
    r"|'([^'\n]{3,60})'|‘([^’\n]{3,60})’"
    r")(?![A-Za-z])"
)


# --------------------------------------------------------------- the catalog


def _clip(text: str, limit: int) -> str:
    """Cut a string to `limit` characters, marked. Total."""
    try:
        s = str(text or "")
        if len(s) <= limit or limit <= 1:
            return s[:limit] if limit > 0 else ""
        return s[: limit - 1].rstrip() + "…"
    except Exception:  # noqa: BLE001
        return ""


def _count(n: int, noun: str = "thing") -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _entries(catalog) -> list[tuple[str, str]]:
    """The catalog as (intent, description) pairs: strings, deduped, in
    catalog order. One malformed entry is skipped rather than raised over,
    because a plugin returning junk must cost its own line and nothing else."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        for c in catalog or ():
            try:
                intent = str(c.get("intent", "") or "").strip()
                desc = str(c.get("description", "") or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if not intent or intent in seen:
                continue
            seen.add(intent)
            out.append((intent, desc))
    except Exception:  # noqa: BLE001
        return out
    return out


def _groups(catalog, table: dict | None = None) -> list[tuple[str, str, list]]:
    """The catalog grouped the way the router groups it: family table order,
    catalog order inside a family, `chat` left out (it is the fallback, not a
    menu item), and anything unassigned kept visible at the end.

    This walks `families.FAMILIES` itself instead of calling
    `families.render_catalog`. That function builds the ROUTING PROMPT: its
    exact bytes are pinned by tests and compared across routing tiers, so a
    menu for a person has no business changing shape with it. Same table, same
    partition, two audiences.
    """
    entries = _entries(catalog)
    by_intent = dict(entries)
    groups: list[tuple[str, str, list]] = []
    claimed: set[str] = set()
    try:
        t = families.FAMILIES if table is None else table
        for name, fam in (t or {}).items():
            members = [(i, by_intent[i]) for i in fam.intents if i in by_intent]
            claimed.update(fam.intents)
            if members:
                groups.append((str(name), str(fam.description or ""), members))
    except Exception as e:  # noqa: BLE001 — a rotted table costs grouping only
        _log.warning("family table unusable (%s) — listing the catalog flat", e)
        groups = []
        claimed = set()
    leftover = [(i, d) for i, d in entries
                if i not in claimed and i != families.CHAT_INTENT]
    if leftover:
        groups.append((families.MISC_FAMILY, _MISC_LABEL, leftover))
    return groups


def _title(name: str) -> str:
    """The human name of a family. Unknown families read as themselves."""
    if name == families.MISC_FAMILY:
        return _MISC_TITLE
    known = _TITLES.get(name)
    if known:
        return known
    plain = str(name or "").replace("_", " ").strip()
    return plain[:1].upper() + plain[1:] if plain else "Other"


def _header_desc(title: str, description: str) -> str:
    """The family description with the title's own words removed from its
    front. `life_admin` is titled "Your day" and described as "your day:
    schedule, mail, …", and "Your day: your day: schedule…" reads like a bug
    even though both halves are correct."""
    try:
        desc = str(description or "").strip()
        low, head = desc.lower(), str(title or "").lower()
        if head and low.startswith(head):
            desc = desc[len(head):].lstrip(" :,-").strip()
        return desc
    except Exception:  # noqa: BLE001
        return str(description or "")


def _quoted_phrase(description: str) -> str:
    """The first phrase the description itself quotes, or "" if it quotes none.

    This is where the examples come from, so it has to be conservative: a
    match must look like something a person would type, which means it holds a
    letter and is not just punctuation left over from prose.
    """
    try:
        for m in _QUOTED_RE.finditer(str(description or "")):
            raw = next((g for g in m.groups() if g), "")
            phrase = raw.strip().strip(",;:")
            if len(phrase) >= 3 and re.search(r"[A-Za-z]", phrase):
                return phrase
    except Exception:  # noqa: BLE001
        pass
    return ""


def _examples(members: list, limit: int = MAX_EXAMPLES) -> list[str]:
    """Up to `limit` things a person could actually text for this family.

    Phrases the descriptions quote come first because they are real wording;
    intents whose description quotes nothing fall back to the intent name,
    which routes on its own. Deduped: several intents of one plugin share a
    description, and showing the same example twice looks broken.
    """
    quoted: list[str] = []
    plain: list[str] = []
    for intent, desc in members:
        phrase = _quoted_phrase(desc)
        (quoted if phrase else plain).append(phrase or intent)
    picks: list[str] = []
    for candidate in quoted + plain:
        if candidate not in picks:
            picks.append(candidate)
        if len(picks) >= limit:
            break
    return picks


# ---------------------------------------------------------------- renderings


def help_text(catalog, table: dict | None = None) -> str:
    """The bare "help" answer: every area, a couple of examples each.

    Returns "" when there is no catalog to describe, so the caller can decide
    what to say instead of this function inventing a menu out of nothing.
    """
    try:
        groups = _groups(catalog, table)
        if not groups:
            return ""
        lines = [_INTRO, ""]
        for name, desc, members in groups:
            title = _title(name)
            head = f"• {title}"
            shown_desc = _header_desc(title, desc)
            if shown_desc:
                head += f": {shown_desc}"
            head += f"  ({_count(len(members))})"
            lines.append(head)
            picks = _examples(members)
            if picks:
                lines.append("   " + "  ·  ".join(f'"{p}"' for p in picks))
        lines.extend(["", _OUTRO])
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — help must never be an error card
        _log.warning("help rendering failed: %s", e)
        return ""


def search(catalog, query: str, table: dict | None = None,
           aliases: dict | None = None) -> str:
    """"help canvas" / "help money": everything whose intent name or
    description contains `query`, grouped by area.

    Substring, not fuzzy: the point is that the long tail is REACHABLE, and a
    filter the user can reason about beats a clever one they cannot.

    `aliases` maps a routable-but-unadvertised intent to the one advertised for
    the same handler. Without it, searching a synonym returns "nothing matches"
    for a word Ymir would have happily accepted, which is a worse failure than
    a long list: the capability exists, answers when typed, and denies existing
    when asked about. With it, the synonym finds its canonical entry and every
    synonym is named on the line, so the user learns the other words too.
    """
    try:
        q = str(query or "").strip().lower()
        if not q:
            return help_text(catalog, table)
        aliases = aliases or {}
        # A synonym matches whatever its canonical intent matches.
        canon_hit = {c for a, c in aliases.items() if q in a.lower()}
        # Canonical intent -> its synonyms, for naming them on the line.
        syn_of: dict[str, list[str]] = {}
        for a, c in aliases.items():
            syn_of.setdefault(c, []).append(a)
        hits = [(name, intent, desc)
                for name, _fdesc, members in _groups(catalog, table)
                for intent, desc in members
                if q in intent.lower() or q in desc.lower() or intent in canon_hit]
        if not hits:
            return (f'Nothing I have matches "{query}".'
                    ' Say "help" for the whole map.')
        # One plugin usually claims several intents off ONE description
        # (assignment / coursework / homework are the same handler), so print
        # that description once and name its synonyms together. Five identical
        # lines is the same wall of text in miniature.
        rows: dict[tuple[str, str], list[str]] = {}
        for name, intent, desc in hits:
            names = [intent] + sorted(syn_of.get(intent, []))
            rows.setdefault((name, desc), []).extend(names)
        lines = [f'"{query}" matches {_count(len(hits))} I can do:', ""]
        shown = list(rows.items())[:MAX_MATCHES]
        current = None
        for (name, desc), intents in shown:
            if name != current:
                lines.append(f"• {_title(name)}")
                current = name
            lines.append(f"   {' / '.join(intents)}: {_clip(desc, MAX_DESC_CHARS)}")
        left = sum(len(v) for v in list(rows.values())[len(shown):])
        if left:
            lines.append("")
            lines.append(f"…and {left} more. Try a more specific word.")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001
        _log.warning("help search failed: %s", e)
        return ""


def capability_summary(
    catalog,
    max_chars: int = SUMMARY_MAX_CHARS,
    table: dict | None = None,
) -> str:
    """The compact, hard-bounded capability block for the chat system prompt.

    One line per family, each naming a few real intents and how many more it
    holds, and the whole block truncated at `max_chars` by dropping whole
    lines. That bound is the contract: this text rides on EVERY chat message,
    so growth in the catalog has to show up as a bigger "+N more" rather than
    as a bigger prompt. Returns "" when there is nothing to say, which leaves
    the caller's own prompt exactly as it was.
    """
    try:
        groups = _groups(catalog, table)
        if not groups:
            return ""
        lines: list[str] = []
        used = len(_SUMMARY_HEAD)
        for name, desc, members in groups:
            named = [i for i, _d in members[:SUMMARY_INTENTS]]
            line = f"- {name}"
            if desc:
                line += f" ({_clip(desc, SUMMARY_DESC_CHARS)})"
            line += ": " + ", ".join(named)
            rest = len(members) - len(named)
            if rest > 0:
                line += f" +{rest} more"
            line = _clip(line, SUMMARY_MAX_LINE)
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            used += len(line) + 1
        if not lines:
            return ""
        return "\n".join([_SUMMARY_HEAD] + lines)
    except Exception as e:  # noqa: BLE001 — no summary beats a broken chat call
        _log.warning("capability summary failed: %s", e)
        return ""
