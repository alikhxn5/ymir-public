"""Meta plugin — help menu, health/status card, and user preferences.

Intents: "help", "status", "prefs" (ports of jarvis handlers/help.py,
status.py, prefs.py).

The dispatcher does not pass the chosen intent into handle(), so this plugin
infers which of its three intents was meant from params (an "intent"/"action"
hint if the router provided one) and text heuristics; "help" is the fallback.

The preference STORE lives at data/prefs.json (atomic writes, merged over
DEFAULTS). Other plugins (rip/convert/movie/watchlist) read it directly;
only this plugin writes it.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from typing import Any

from .. import catalog_help, log
from ..audit import emit as audit_emit
from ..config import DATA, ROOT
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.meta")

HEARTBEAT = ROOT / ".heartbeat"
PREFS_PATH = DATA / "prefs.json"

# Built-in defaults — always present in prefs_all()/pref_get() even if the
# file is missing or doesn't mention them.
DEFAULTS: dict[str, Any] = {
    "mp3_bitrate": "192k",
    "region": "US",
}

# Keys we let the user set, and their human-friendly labels for confirmations.
_LABELS = {
    "mp3_bitrate": "MP3 bitrate",
    "region": "region",
    "rip_max_seconds": "rip length cap (seconds)",
}


# --------------------------------------------------------------------------- #
# prefs store (blocking; tiny JSON file — run via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

def _prefs_load() -> dict[str, Any]:
    """Read the raw stored overrides. Returns {} on any error."""
    try:
        raw = json.loads(PREFS_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _prefs_save(data: dict[str, Any]) -> None:
    """Atomically write the overrides dict (temp file + os.replace)."""
    PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(PREFS_PATH.parent), prefix=".prefs.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, str(PREFS_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def prefs_set(key: str, value: Any) -> None:
    key = str(key)
    store = _prefs_load()
    old = store.get(key, DEFAULTS.get(key))
    store[key] = value
    _prefs_save(store)
    # Audit the config change (Pillar 2). Nesting old/new under the pref key
    # lets the audit layer's key-based redaction blank the values should a
    # secret-named pref ever appear. Best-effort — never raises.
    audit_emit(actor="owner", action="prefs.set", target=key,
               args={key: {"old": old, "new": value}})


def prefs_all() -> dict[str, Any]:
    """DEFAULTS merged with the stored overrides (overrides win)."""
    merged = dict(DEFAULTS)
    merged.update(_prefs_load())
    return merged


# --------------------------------------------------------------------------- #
# prefs parsing (ported from jarvis handlers/prefs.py)
# --------------------------------------------------------------------------- #

# Phrases that mean "tell me my current settings".
_SHOW_RE = re.compile(
    r"\b(show|list|what(?:'s| is| are)?|view|see|get)\b.*\b"
    r"(pref|prefs|preference|setting|settings|config)\b",
    re.IGNORECASE,
)

# A bitrate like 320k / 256 / 192kbps. Captures the numeric value.
_BITRATE_RE = re.compile(r"\b(\d{2,4})\s*k?(?:bps|bit)?\b", re.IGNORECASE)

# A region/country code (2-3 letters) following a region keyword.
_REGION_RE = re.compile(
    r"\bregion\b(?:\s+(?:to|=|:|is|as|of))?\s+([A-Za-z]{2,3})\b", re.IGNORECASE
)

# Generic "set <key> to <value>" / "default <key> <value>" forms.
_SET_RE = re.compile(
    r"\b(?:set|default|change|make|use)\b\s+(.+?)\s+(?:to|=|:|as)\s+(.+)$",
    re.IGNORECASE,
)


def _normalize_bitrate(raw: str) -> str:
    raw = (raw or "").strip().lower()
    m = re.search(r"(\d{2,4})", raw)
    if not m:
        return raw
    return m.group(1) + "k"


def _normalize_key(raw: str) -> str | None:
    """Map a fuzzy key phrase to a known preference key, or None."""
    k = (raw or "").strip().lower()
    if "bitrate" in k or "mp3" in k or "bit rate" in k:
        return "mp3_bitrate"
    if "region" in k or "country" in k or "locale" in k:
        return "region"
    if "rip" in k and ("max" in k or "second" in k or "length" in k or "cap" in k):
        return "rip_max_seconds"
    if k in _LABELS:
        return k
    return None


def _coerce_value(key: str, raw: str) -> str:
    v = (raw or "").strip().strip("\"'").strip()
    if key == "mp3_bitrate":
        return _normalize_bitrate(v)
    if key == "region":
        m = re.match(r"[A-Za-z]{2,3}", v)
        return m.group(0).upper() if m else v.upper()
    if key == "rip_max_seconds":
        m = re.search(r"\d+", v)
        return m.group(0) if m else v
    return v


def _apply_params(params: dict) -> dict:
    """Pull any pref values the router already extracted into params."""
    out: dict = {}
    params = params or {}
    for raw_key, raw_val in params.items():
        key = _normalize_key(str(raw_key))
        if key and raw_val not in (None, ""):
            out[key] = _coerce_value(key, str(raw_val))
    # Some classifiers pass {"key": ..., "value": ...}.
    if "key" in params and "value" in params:
        key = _normalize_key(str(params.get("key")))
        if key and params.get("value") not in (None, ""):
            out[key] = _coerce_value(key, str(params.get("value")))
    return out


def _parse_text(text: str) -> dict:
    """Best-effort parse of recognized prefs from free-form text."""
    out: dict = {}
    text = text or ""

    m = _SET_RE.search(text)
    if m:
        key = _normalize_key(m.group(1))
        if key:
            out[key] = _coerce_value(key, m.group(2))

    if "region" not in out:
        rm = _REGION_RE.search(text)
        if rm:
            out["region"] = _coerce_value("region", rm.group(1))

    if "mp3_bitrate" not in out:
        low = text.lower()
        if "mp3" in low or "bitrate" in low or "bit rate" in low:
            bm = _BITRATE_RE.search(text)
            if bm:
                out["mp3_bitrate"] = _normalize_bitrate(bm.group(1))

    return out


def _format_all() -> str:
    current = prefs_all()
    lines = ["Your settings:"]
    for key in ("mp3_bitrate", "region", "rip_max_seconds"):
        if key in current:
            lines.append(f"- {_LABELS.get(key, key)}: {current[key]}")
    for key in sorted(current):
        if key not in _LABELS:
            lines.append(f"- {key}: {current[key]}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# help
# --------------------------------------------------------------------------- #

#: The FALLBACK help, kept only for the case where a plugin runs with no
#: catalog in its Context (a surface built without a Dispatcher, or a test).
#: It is not the answer any more: it was written on 2026-07-16, it names seven
#: of the 134 live intents, and a menu that has to be hand-edited is a menu
#: that goes stale silently. `ymir.catalog_help` generates the real one from
#: the catalog the router is shown.
_HELP_TEXT = (
    "Hi, I'm Ymir. Here's what I can do — just text me:\n"
    "\n"
    "🎬 Find where to watch a movie\n"
    '   "where can I watch Dune"  ·  "is Interstellar streaming?"\n'
    "\n"
    "🎵 Save a song to Apple Music\n"
    "   paste a SoundCloud or YouTube link\n"
    '   "download https://soundcloud.com/..."\n'
    "\n"
    "💿 Rip a track to an MP3 file\n"
    '   "rip this to mp3 and send me the file" + a SC/YT link\n'
    "\n"
    "🔄 Convert / compress files (attach the file)\n"
    '   "convert this to mp3"  ·  "make this a jpg"\n'
    '   "compress this"  ·  "merge these PDFs"  ·  "split this PDF"\n'
    "   audio/video, PDF, Word, images all work\n"
    "\n"
    "👀 Watchlist alerts\n"
    '   "watch Dune"  ·  "watch artist Aphex Twin <link>"\n'
    '   "show watchlist"  — I ping you when something lands\n'
    "\n"
    "⚙️ Settings & health\n"
    '   "status"  ·  "show prefs"  ·  "use 320k mp3"  ·  "default region UK"\n'
    "\n"
    "💬 Ask me anything else\n"
    '   "what\'s the capital of France?"\n'
    "\n"
    'Say "help" anytime to see this again.'
)

# "help canvas", "help me with money": the word to filter the menu by. Only a
# SHORT tail counts. "help me draft an email to my landlord" is someone asking
# for work to be done, not a request to grep the catalog for "draft", and the
# router sends that kind of message elsewhere anyway.
_HELP_QUERY_RE = re.compile(r"^\s*help\b[\s:,-]*(?P<rest>.*)$", re.IGNORECASE)
_QUERY_SKIP = {"me", "with", "about", "on", "for", "my", "the", "a", "an",
               "please", "you", "your", "can", "do"}
_QUERY_MAX_WORDS = 4


def _help_query(text: str) -> str:
    """The word "help <word>" wants the menu filtered by, or "" for the whole
    menu. One word, because the filter downstream is a substring match and a
    multi-word phrase would match nothing while looking like it should."""
    m = _HELP_QUERY_RE.match(text or "")
    if not m:
        return ""
    words = re.findall(r"[A-Za-z0-9_-]+", m.group("rest"))
    if not words or len(words) > _QUERY_MAX_WORDS:
        return ""
    for w in words:
        if w.lower() not in _QUERY_SKIP:
            return w.lower()
    return ""


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #

def _fmt_age(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    m = seconds / 60
    if m < 90:
        return f"{m:.0f}m"
    return f"{m / 60:.1f}h"


def _heartbeat_line() -> str:
    try:
        age = time.time() - HEARTBEAT.stat().st_mtime
    except OSError:
        return "❤️ Heartbeat: missing (loop may not be running)"
    mark = "❤️" if age < 60 else "💔"
    return f"{mark} Heartbeat: {_fmt_age(age)} ago"


def _tasks_lines(ctx: Context) -> list[str]:
    try:
        running = ctx.tasks.running()
        recent = ctx.tasks.list(limit=5)
    except Exception:  # noqa: BLE001
        return ["⚙️ Tasks: (unavailable)"]
    lines = [f"⚙️ Tasks: {running} running, {len(recent)} recent"]
    for r in recent[:3]:
        lines.append(f"   {r['name']} [{r['state']}] {r['elapsed']}s")
    return lines


def _memory_line(ctx: Context) -> str:
    try:
        s = ctx.memory.stats()
        return f"🧠 Memory: {s['total_messages']} messages ({s['last_24h']} last 24h)"
    except Exception:  # noqa: BLE001
        return "🧠 Memory: (unavailable)"


def _usage_line(ctx: Context) -> str:
    usage = getattr(ctx.brain, "usage", None)
    if not usage:
        return "📊 Usage: (not tracked)"
    try:
        t = usage.today()
        return (
            f"📊 Usage today: {t['total']:,}/{t['cap']:,} tokens "
            f"(~${t['est_cost_usd']:.2f})"
        )
    except Exception:  # noqa: BLE001
        return "📊 Usage: (unavailable)"


def _status_card(ctx: Context) -> str:
    lines = ["🩺 Ymir status", _heartbeat_line()]
    lines.extend(_tasks_lines(ctx))
    lines.append(_memory_line(ctx))
    lines.append(_usage_line(ctx))
    store = prefs_all()
    parts = [f"{k}={store[k]}" for k in ("mp3_bitrate", "region") if k in store]
    lines.append("Prefs: " + (", ".join(parts) if parts else "(defaults)"))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

_STATUS_RE = re.compile(
    r"\b(status|health|healthy|alive|uptime|usage|running|heartbeat)\b", re.IGNORECASE
)
_PREFS_HINT_RE = re.compile(
    r"\b(pref|prefs|preference|setting|settings|config|bitrate|region|default)\b",
    re.IGNORECASE,
)


class MetaPlugin(Plugin):
    name = "meta"
    intents = ("help", "status", "prefs")
    description = "Ymir itself: capability menu, health/usage status, user settings."
    timeout = 30.0

    def catalog_entries(self) -> list[dict]:
        # Per-intent descriptions so the router can discriminate.
        return [
            {"intent": "help", "description":
                "Explain what Ymir can do (capability menu / 'what can you do')."},
            {"intent": "status", "description":
                "Report Ymir's own health: heartbeat, tasks, memory, token usage."},
            {"intent": "prefs", "description":
                "Show or change user settings (mp3 bitrate, region), e.g. "
                "'use 320k mp3', 'default region UK', 'show prefs'."},
        ]

    @staticmethod
    def _which_intent(msg: Message, params: dict) -> str:
        """The dispatcher doesn't pass the routed intent, so infer it."""
        hint = str((params or {}).get("intent") or (params or {}).get("action") or "")
        if hint in ("help", "status", "prefs"):
            return hint
        text = msg.text or ""
        # Prefs first when the message names a setting or uses a set-verb form.
        if _SHOW_RE.search(text) or _parse_text(text) or _apply_params(params):
            return "prefs"
        if _STATUS_RE.search(text):
            return "status"
        if _PREFS_HINT_RE.search(text):
            return "prefs"
        return "help"

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        intent = self._which_intent(msg, params)
        _log.info("meta %s", log.kv(intent=intent))

        if intent == "status":
            # Built on the loop: memory's sqlite connection is bound to the
            # main thread, and every read here is a tiny in-process call.
            return Reply(text=_status_card(ctx))
        if intent == "prefs":
            return await self._prefs(msg, params, ctx)
        return Reply(text=self._help(msg, ctx))

    @staticmethod
    def _help(msg: Message, ctx: Context) -> str:
        """The capability menu, generated from the catalog the router sees.

        Pure string work over a list the dispatcher already assembled, so it
        runs on the loop rather than through ctx.tasks: nothing here reads a
        file or makes a call. A Context with no catalog (a surface built
        without a Dispatcher) still gets the frozen text, which is stale but
        better than an empty reply.
        """
        catalog = list(getattr(ctx, "catalog", None) or ())
        query = _help_query(msg.text or "")
        _log.info("help %s", log.kv(query=query or "-", intents=len(catalog)))
        if not catalog:
            return _HELP_TEXT
        rendered = (catalog_help.search(catalog, query, aliases=getattr(ctx, "intent_aliases", None)) if query
                    else catalog_help.help_text(catalog))
        return rendered or _HELP_TEXT

    async def _prefs(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "").strip()

        # "show prefs" / "what are my settings" -> list everything.
        if _SHOW_RE.search(text):
            return Reply(text=await ctx.tasks.run_sync(_format_all))

        # Gather recognized prefs from router params first, then text.
        updates = _apply_params(params)
        for k, v in _parse_text(text).items():
            updates.setdefault(k, v)

        if not updates:
            current = await ctx.tasks.run_sync(_format_all)
            return Reply(
                text=(
                    "I couldn't tell which setting to change. Try:\n"
                    "- \"default region UK\"\n"
                    "- \"use 320k mp3\"\n"
                    "- \"show prefs\" to see current settings.\n\n"
                    + current
                )
            )

        def apply() -> str:
            applied = []
            for key, value in updates.items():
                prefs_set(key, value)
                applied.append(f"{_LABELS.get(key, key)} = {value}")
            return "Updated " + "; ".join(applied) + "."

        return Reply(text=await ctx.tasks.run_sync(apply))
