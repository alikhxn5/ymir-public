"""Garage plugin — assistant for an S14 LS-swap build with a Z32 (300ZX)
transmission, managed by a Holley Terminator X. Ported from jarvis.

Intent: "garage". Three layers, cheapest first:

  1. Build-log commands (local, no AI spend, never lose data):
       "log <entry>" / "add <entry>"      -> append a timestamped line,
                                             skipping exact duplicates.
       "build log" / "show log" / "log"   -> read the log back (tail,
                                             iMessage-friendly truncation).
       "parts" / "parts list"             -> same log (it doubles as the
                                             running parts list).
     The log lives at data/garage/buildlog.md, created on demand. Writes are
     atomic-append (flush + fsync) and deduped.

  2. Curated reference (_garage_kb) — stable build-specific facts answer
     instantly with no AI spend, and also ground the model below.

  3. Anything else goes to ctx.brain.chat with an automotive-expert system
     prompt plus any matching curated ground truth.
     TODO: jarvis delegated these to a web-grounded agent (web_search /
     web_fetch with citations); Ymir's brain.chat is NOT web-grounded yet,
     so answers come from model knowledge + the curated KB only.

Replies are plain text. The handler never raises out to the dispatcher.
"""

from __future__ import annotations

import os
from datetime import datetime

from .. import log
from ..config import DATA
from ..events import Message, Reply
from . import _garage_kb as garage_kb
from .base import Context, Plugin

_log = log.get("plugins.garage")

GARAGE_DIR = DATA / "garage"
BUILDLOG_PATH = GARAGE_DIR / "buildlog.md"

# How many of the most-recent log lines to send back, and the overall character
# budget, so a long build log stays inside iMessage's practical limits.
_LOG_TAIL = 40
_LOG_CHAR_BUDGET = 3500

# Expert framing used as the system prompt for open-ended questions. Adapted
# from jarvis: the web_search/web_fetch instructions are dropped because
# brain.chat has no tools (TODO: restore web grounding when Ymir grows it).
_EXPERT_SYSTEM = (
    "You are a veteran automotive build specialist answering a hands-on "
    "question about a specific project car. The build is a Nissan S14 chassis "
    "with a GM LS engine swap, mated to a Nissan 300ZX (Z32) manual "
    "transmission, all managed by a Holley Terminator X standalone ECU.\n"
    "When relevant, be precise about: the Terminator X crankshaft reluctor / "
    "trigger setup (24x vs 58x reluctor wheel tooth count) and cam sync, and "
    "how to configure it for the LS variant in use; the LS-to-Z32 driveline "
    "interface (bellhousing adapter plate, correct flywheel, clutch, and "
    "starter combination, plus pilot bearing and input-shaft fitment); TPS and "
    "IAC autoset procedures in the Terminator X software; building and tuning "
    "the base map (target AFR, idle, timing); and factory torque specs for the "
    "fasteners involved. Give step-by-step, shop-floor-practical guidance with "
    "real numbers. You cannot browse the web right now, so flag any figure "
    "that should be verified against the Holley manual, the factory service "
    "manual, or the adapter kit's instructions. If something depends on the "
    "exact LS variant, gearbox year, or Terminator X kit, say so and state "
    "your assumption. Reply in plain text (no markdown), tight and useful."
)


# --------------------------------------------------------------------------- #
# sync helpers (file IO — always run via ctx.tasks.run_sync)
# --------------------------------------------------------------------------- #

def _ensure_log() -> None:
    """Create the garage dir and an empty build-log file if missing."""
    os.makedirs(GARAGE_DIR, exist_ok=True)
    if not BUILDLOG_PATH.exists():
        with open(BUILDLOG_PATH, "w", encoding="utf-8") as f:
            f.write("# Build Log — S14 LS swap / Z32 trans / Terminator X\n\n")


def _already_logged(entry: str) -> bool:
    """True if a line with this exact entry text (ignoring the timestamp) is
    already present. Best-effort; on any read error returns False so we never
    block a legitimate log write."""
    try:
        needle = entry.strip().lower()
        with open(BUILDLOG_PATH, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line.startswith("- "):
                    continue
                # Strip "- <stamp> — " to compare just the note text.
                note = line
                if "—" in line:
                    note = line.split("—", 1)[1]
                if note.strip().lower() == needle:
                    return True
    except Exception:
        return False
    return False


def _append_log(entry: str) -> str:
    """Append one deduped, timestamped entry. Returns the reply text."""
    if not entry:
        return (
            "What should I log? Try: log installed LS-to-Z32 adapter plate, "
            "torqued bellhousing bolts to spec."
        )
    try:
        _ensure_log()
        if _already_logged(entry):
            return f"Already in the log: {entry}"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        line = f"- {stamp} — {entry}\n"
        # Append + flush + fsync so a crash can't lose the just-logged line.
        with open(BUILDLOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        return f"Logged: {entry}"
    except Exception as e:
        return f"Couldn't write to the build log: {e}"


def _read_log() -> str:
    """Return the tail of the build log, trimmed to the character budget."""
    try:
        _ensure_log()
        with open(BUILDLOG_PATH, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception as e:
        return f"Couldn't read the build log: {e}"

    # Keep only real entry lines (skip the markdown title / blank lines).
    entries = [ln for ln in lines if ln.strip().startswith("- ")]
    if not entries:
        return (
            "Build log is empty. Add to it with: log <note> "
            "(e.g. log ordered Z32 bellhousing adapter plate)."
        )

    total = len(entries)
    shown = entries[-_LOG_TAIL:]
    header = f"Build log ({total} entr{'y' if total == 1 else 'ies'}"
    if total > len(shown):
        header += f", showing last {len(shown)}"
    header += "):"
    body = header + "\n" + "\n".join(shown)

    # Character budget guard: trim oldest shown lines until we fit.
    while len(body) > _LOG_CHAR_BUDGET and len(shown) > 1:
        shown = shown[1:]
        body = (
            f"Build log ({total} entries, showing last {len(shown)}):\n"
            + "\n".join(shown)
        )
    return body


def _parse_log_command(text: str, low: str) -> str | None:
    """If the message is an 'add to log' command, return the entry text (which
    may be "" when no note was given); otherwise None.

    Accepts: "log <x>", "log: <x>", "log - <x>", "add <x>", "add to log <x>",
    "add to log: <x>". Case-insensitive, tolerant of :/-/space separators.
    """
    for prefix in ("add to log", "add to build log", "log", "add"):
        if low == prefix:
            return ""  # bare command, no note -> prompt for one
        if low.startswith(prefix):
            rest = text[len(prefix):]
            # Require a separator so we don't eat words like "logistics"
            # or "address" — the char after the prefix must be space/:/-.
            if rest[:1] in (" ", ":", "-"):
                return rest.lstrip(" :-").strip()
    return None


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class GaragePlugin(Plugin):
    name = "garage"
    intents = ("garage",)
    description = (
        "S14 LS-swap / Z32 trans / Terminator X build assistant: build-log "
        "notes ('log <note>', 'build log', 'parts') and automotive questions."
    )
    timeout = 120.0

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        try:
            # Router params may be incomplete — the raw message is canonical
            # here because the log-command grammar lives in the text itself.
            text = (msg.text or params.get("text") or params.get("query") or "").strip()
            low = text.lower()

            # --- Build-log commands (local, no AI spend) ------------------ #
            entry = _parse_log_command(text, low)
            if entry is not None:
                return Reply(text=await ctx.tasks.run_sync(_append_log, entry))

            if low in ("build log", "show log", "log", "buildlog",
                       "parts", "parts list", "show parts", "part list"):
                return Reply(text=await ctx.tasks.run_sync(_read_log))

            # Empty message -> usage hint (no AI spend).
            if not text:
                return Reply(
                    text="What do you need on the build? Ask a question (e.g. "
                    "crank reluctor 24x vs 58x, Z32 bellhousing adapter, base "
                    "timing setup), or use 'log <note>' to add to the build log "
                    "and 'parts' / 'build log' to read it back.\n\n"
                    + garage_kb.TOPICS_LINE
                )

            # Explicit request for the reference menu (no AI spend).
            if low in ("topics", "reference", "help", "what do you know",
                       "what can you help with"):
                return Reply(text=garage_kb.TOPICS_LINE)

            # --- Curated reference: instant, grounded, no AI spend -------- #
            curated = garage_kb.lookup(text)
            if curated is not None:
                return Reply(text=curated)

            # --- Everything else -> the brain, grounded by the KB --------- #
            # TODO: not web-grounded — jarvis used a web-searching agent here.
            system = _EXPERT_SYSTEM
            grounding = garage_kb.grounding_for(text)
            if grounding:
                system += (
                    "\n\nVetted reference facts for THIS build (treat as "
                    "ground truth):\n" + grounding
                )
            prompt = "The mechanic asks:\n" + text
            if msg.attachments:
                prompt += "\n\n[attached files: " + ", ".join(msg.attachments) + "]"
            answer = await ctx.brain.chat(prompt, system=system)
            return Reply(text=answer or "I couldn't find an answer for that.")
        except Exception as e:  # a handler must never raise out to the loop
            _log.exception("garage handler failed")
            return Reply(text=f"Sorry, the garage assistant hit a snag: {e}")
