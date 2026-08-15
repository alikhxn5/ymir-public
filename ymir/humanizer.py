"""Humanizer — everything Ymir sends AS the user sounds like the user.

A cross-cutting layer, not a plugin: any outbound communication Ymir composes
on the user's behalf (email replies, iMessage/Telegram drafts, DMs) is passed
through humanize() before it goes out, so it never reads as AI.

Two inputs make it work:
  1. A learned VOICE PROFILE — mined from the messages the user has actually
     sent (their own iMessage history in chat.db, is_from_me=1): message
     length, capitalization habits, emoji/punctuation use, contractions,
     common openers/closers, slang. Refreshed periodically, cached to
     data/voice_profile.json.
  2. PER-THREAD samples — the last few messages the user really sent to THIS
     specific recipient, so tone matches the relationship (loose with a
     friend, sharp with a colleague) instead of one flat style.

The rewrite runs on the Max plan (Brain.rewrite / _cc), so there is no API cost.
It deliberately does NOT run on Brain.chat: this is the one Ymir call whose
output leaves the machine, and chat() would give it the owner's persona, rolled
up private digests, keyword-selected private learnings and four tools. See
Brain.rewrite for the whole argument.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from . import log
from .config import DATA

_log = log.get("humanizer")

CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
PROFILE = DATA / "voice_profile.json"

# AI tells the humanizer must scrub even if the profile misses them.
# Sourced from the user's own email-drafter voice spec (~/coursework/voice.md
# lineage) — their curated list, not a generic one.
_AI_TELLS = [
    # chatbot artifacts / sycophancy
    "I'd be happy to", "I'd be glad to", "Certainly!", "Of course!",
    "Great question", "I hope this helps", "You're absolutely right",
    "Rest assured", "Please don't hesitate", "feel free to", "As an AI",
    "Let me know if you", "I understand that",
    # AI vocabulary
    "delve", "crucial", "pivotal", "vibrant", "tapestry", "testament",
    "underscore", "showcase", "foster", "leverage", "robust", "seamless",
    "garner", "align with", "Additionally,", "Furthermore,", "Moreover,",
    "In conclusion", "It's worth noting",
    # filler / hedging
    "in order to", "could potentially", "possibly",
]

# MOST of the list above is TAUGHT, not deleted. The distinction is grammatical
# and it decides which entries the safety net may touch at all.
#
# A tell is safe to delete only when the whole span is a self-contained
# discourse move, so that removing it leaves a sentence that still parses.
# "Certainly!" and "Additionally," are. Content words are not, because they hold
# a syntactic slot: strike the verb out of "we can leverage this" and the user
# sends "we can this"; strike the noun out of "a testament to her work" and they
# send "a to her work"; strike the adjective out of "the system is robust" and
# they send "the system is". Hedges are worse than ungrammatical, they are
# wrong: "possibly friday" becomes "friday", a maybe promoted to a commitment in
# a message the recipient will hold the user to.
#
# All of them stay in `_AI_TELLS` because `_TELLS_GUIDE` still tells the MODEL to
# write around them, and a model rephrasing a sentence is exactly the right tool
# for this. Post-hoc deletion is not. The hard rule twenty lines up promises to
# preserve meaning EXACTLY, and the safety net must not be the thing breaking it.
_SAFE_TO_DELETE = {
    "certainly!", "of course!", "great question", "i hope this helps",
    "you're absolutely right", "rest assured", "as an ai",
    "additionally,", "furthermore,", "moreover,", "in conclusion",
}


def _tell_pattern(tell: str) -> re.Pattern[str]:
    """Whole-word matcher for one tell, plus whatever whitespace trails it.

    The boundaries are conditional rather than unconditional because several
    tells end in punctuation ("Certainly!", "Additionally,"). `\\b` between a
    comma and a space never matches, so wrapping every entry would quietly
    disable those without failing anywhere visible. Add a boundary only on an
    end that is actually a word character.

    Without any boundary at all, which is what this used to be, `re.sub` ate
    matches from the middle of ordinary words: "possibly" inside "impossibly"
    left the reader "im tight", and "crucial" inside "crucially" left
    "matters ly". Both went out under the user's name.
    """
    body = re.escape(tell)
    if tell[:1].isalnum():
        body = r"\b" + body
    if tell[-1:].isalnum():
        body = body + r"\b"
    return re.compile(body + r"\s*", re.I)


#: (tell, compiled matcher) for every tell the scrubber may actually delete.
_SCRUB_TELLS = [(t, _tell_pattern(t)) for t in _AI_TELLS
                if t.lower() in _SAFE_TO_DELETE]

# The user's own written-out "what makes this read as AI" audit, from their
# email-drafter spec. Injected into the rewrite prompt so the model applies
# exactly the standard they wrote for themselves.
_TELLS_GUIDE = (
    "Strip every AI tell before returning the message:\n"
    "- AI vocabulary: delve, crucial, pivotal, vibrant, tapestry, testament,"
    " underscore, showcase, foster, leverage, robust, seamless, garner,"
    " align with, additionally.\n"
    "- Copula avoidance: write 'is/are/has', not 'serves as / stands as /"
    " boasts'.\n"
    "- No rule-of-three lists and no false ranges ('from X to Y').\n"
    "- No negative parallelism ('It's not just X, it's Y').\n"
    "- No superficial -ing tails ('...ensuring alignment', '...highlighting"
    " the importance of').\n"
    "- No chatbot artifacts or sycophancy ('Great question!', 'I hope this"
    " helps', 'Certainly!', 'You're absolutely right').\n"
    "- No em-dash overuse (use commas or periods), no curly quotes (use"
    " straight '), no mechanical boldface, no Title Case Headings.\n"
    "- No hedging stacks ('could potentially possibly' -> 'may') and no filler"
    " ('in order to' -> 'to').\n"
    "Then add a pulse: vary sentence length, let a real aside through when it"
    " fits, use 'I' naturally, prefer a specific detail over a vague claim.\n"
    "Final pass — ask yourself: what still makes this read as AI-generated?"
    " Name the tells, then return only the version that survives that audit."
)


# --------------------------------------------------------------- profile mine


def _decode_attributed_body(blob: bytes | None) -> str | None:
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
        return blob[j:j + length].decode("utf-8", errors="replace").strip() or None
    except Exception:
        return None


def _sent_messages(limit: int = 1500, handle: str | None = None) -> list[str]:
    """The user's own outgoing messages (is_from_me=1), newest first.

    If handle is given, scope to messages sent to that person (per-thread
    style). Read-only chat.db access.
    """
    if not CHAT_DB.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{CHAT_DB}?mode=ro", uri=True, check_same_thread=False)
    except sqlite3.OperationalError:
        return []
    try:
        params: list = []
        where = ["m.is_from_me = 1", "m.item_type = 0",
                 "(m.associated_message_type = 0 OR m.associated_message_type IS NULL)"]
        join = ""
        if handle:
            join = "JOIN chat_message_join cmj ON cmj.message_id = m.ROWID " \
                   "JOIN chat c ON c.ROWID = cmj.chat_id"
            where.append("c.chat_identifier = ?")
            params.append(handle)
        sql = (f"SELECT m.text, m.attributedBody FROM message m {join} "
               f"WHERE {' AND '.join(where)} ORDER BY m.ROWID DESC LIMIT ?")
        params.append(limit)
        out = []
        for text, attr in conn.execute(sql, params):
            body = (text or "").strip() or _decode_attributed_body(attr)
            if body and not body.startswith(("⚡", "🤖")):  # skip Ymir's own sends
                out.append(body)
        return out
    finally:
        conn.close()


_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F0FF]"
)


def build_profile(samples: list[str]) -> dict:
    """Distill style stats from real sent messages."""
    if not samples:
        return {"n": 0}
    lengths = [len(s) for s in samples]
    words = [len(s.split()) for s in samples]
    lower_starts = sum(1 for s in samples if s[:1].islower())
    no_end_punct = sum(1 for s in samples if s and s[-1] not in ".!?")
    emoji_msgs = sum(1 for s in samples if _EMOJI.search(s))
    all_emoji = Counter(_EMOJI.findall(" ".join(samples)))
    lol_style = Counter()
    for pat in ("lol", "lmao", "haha", "fr", "ngl", "tbh", "idk", "ok", "okay",
                "yeah", "yea", "yep", "nah", "bet", "word", "u", "ur", "rn"):
        c = sum(1 for s in samples if re.search(rf"\b{pat}\b", s.lower()))
        if c:
            lol_style[pat] = c
    openers = Counter(s.split()[0].lower() for s in samples if s.split())
    return {
        "n": len(samples),
        "avg_chars": round(sum(lengths) / len(lengths), 1),
        "avg_words": round(sum(words) / len(words), 1),
        "lowercase_start_pct": round(100 * lower_starts / len(samples)),
        "no_end_punctuation_pct": round(100 * no_end_punct / len(samples)),
        "emoji_msg_pct": round(100 * emoji_msgs / len(samples)),
        "top_emoji": [e for e, _ in all_emoji.most_common(8)],
        "slang": [w for w, _ in lol_style.most_common(12)],
        "common_openers": [w for w, _ in openers.most_common(8)],
    }


def profile_summary(p: dict) -> str:
    """Human-readable style card for the rewrite prompt."""
    if not p or p.get("n", 0) < 5:
        return ("(Not enough sent-message history to profile the user's voice"
                " yet — keep it natural, conversational, and un-corporate.)")
    parts = [
        f"Based on {p['n']} of the user's real sent messages:",
        f"- Typical length: ~{p['avg_words']} words ({p['avg_chars']} chars). Match this — do not pad.",
        f"- Starts messages lowercase {p['lowercase_start_pct']}% of the time.",
        f"- Skips ending punctuation {p['no_end_punctuation_pct']}% of the time.",
        f"- Uses emoji in {p['emoji_msg_pct']}% of messages"
        + (f" (favorites: {' '.join(p['top_emoji'])})" if p.get("top_emoji") else "") + ".",
    ]
    if p.get("slang"):
        parts.append(f"- Common words/slang: {', '.join(p['slang'])}.")
    if p.get("common_openers"):
        parts.append(f"- Often opens with: {', '.join(p['common_openers'])}.")
    return "\n".join(parts)


# ------------------------------------------------------------------ humanizer


_REGISTER = {
    "friend": "a close friend — casual, warm, loose grammar and slang are fine",
    "colleague": "a work colleague — friendly but professional, clear and competent, lightly warm",
    "professional": "a professional/stranger — polite, concise, respectful, no slang",
    "family": "family — warm, familiar, relaxed",
    "unknown": "someone whose relationship is unclear — friendly-neutral, match their apparent tone",
}


class Humanizer:
    def __init__(self, cfg, brain):
        self.cfg = cfg
        self.brain = brain
        self._profile: dict | None = None
        self._profile_ts = 0.0

    def _load_or_mine(self) -> dict:
        opts = self.cfg.extras.get("humanizer", {})
        ttl = float(opts.get("refresh_hours", 24)) * 3600
        now = time.time()
        if self._profile is not None and now - self._profile_ts < ttl:
            return self._profile
        if PROFILE.exists() and now - PROFILE.stat().st_mtime < ttl:
            try:
                self._profile = json.loads(PROFILE.read_text())
                self._profile_ts = now
                return self._profile
            except (OSError, ValueError):
                pass
        samples = _sent_messages(int(opts.get("sample_size", 1500)))
        prof = build_profile(samples)
        try:
            PROFILE.write_text(json.dumps(prof, indent=1))
        except OSError:
            pass
        self._profile, self._profile_ts = prof, now
        _log.info("voice profile built %s", log.kv(messages=prof.get("n", 0)))
        return prof

    async def humanize(
        self,
        draft: str,
        channel: str = "imessage",
        relationship: str = "unknown",
        recipient_handle: str | None = None,
        intent: str = "",
    ) -> str:
        """Rewrite `draft` in the user's authentic voice for this channel and
        relationship. Runs on the Max plan; falls back to the draft on error.

        Goes through `brain.rewrite`, never `brain.chat`. The draft is derived
        from a third party's message and the result is sent back to them, so
        this call gets no tools, no owner memory and no persona. See
        Brain.rewrite for the full argument.
        """
        opts = self.cfg.extras.get("humanizer", {})
        if opts.get("enabled") is False:
            return draft

        prof = await _run(self.brain, self._load_or_mine)
        card = profile_summary(prof)

        # Per-thread samples for tone-matching this specific person. Handed to
        # rewrite() as an explicit argument rather than pasted into the prompt:
        # that is the only history the call accepts, so "which of the user's own
        # words went into this message" is answerable from the call site.
        samples: list[str] = []
        if recipient_handle:
            recents = await _run(self.brain, _sent_messages, 12, recipient_handle)
            samples = list(recents[:8])

        chan = {
            "imessage": "a text message (iMessage) — short, casual, no greeting/sign-off unless the user usually adds one",
            "telegram": "a Telegram message — short, casual",
            "email": "an email — respect email norms but still sound like a real person, not a template",
        }.get(channel, "a message")
        reg = _REGISTER.get(relationship, _REGISTER["unknown"])
        # `intent` is the calling plugin's own label for the job (inbox.py
        # passes "email_draft"). It was accepted and then dropped, which made
        # the signature a lie. Forwarded rather than deleted, for two reasons:
        # knowing whether this is a reply, a follow-up or a cold note genuinely
        # changes the register, and inbox.py calls humanize() inside a bare
        # `except Exception`, so removing the parameter would have degraded that
        # path to the un-humanized draft without raising anywhere visible.
        purpose = f"- What this is: {intent.strip().replace('_', ' ')}.\n" if intent.strip() else ""

        system = (
            "You rewrite a draft message so it sounds EXACTLY like the user wrote"
            " it themselves — never like an AI. This goes out under the user's"
            " name, so it must pass as authentically theirs.\n\n"
            f"{card}\n\n"
            "Hard rules:\n"
            "- Preserve the draft's meaning, facts, names, dates, links, and any"
            " commitments EXACTLY. Never add or drop information.\n"
            "- Match the user's real length, capitalization, punctuation and"
            " emoji habits above. If they text in lowercase with no periods, so"
            " do you.\n"
            "- Sound human: contractions, natural rhythm, the user's slang where"
            " it fits. Not perfect — real.\n"
            f"- This is {chan}, going to {reg}.\n"
            + purpose
            + "\n"
            + _TELLS_GUIDE
            + "\n\nOutput ONLY the rewritten message. No quotes, no preamble, no"
            " explanation."
        )
        prompt = f"Draft to rewrite in my voice:\n{draft}"

        try:
            # No max_tokens: the headless `claude -p` backend, the only live
            # one, has no flag for it, so the 1200 that used to sit here was
            # never applied to anything. The rewrite is bounded by the draft it
            # is given, not by a budget.
            out = await self.brain.rewrite(prompt, system=system, samples=samples)
        except Exception:  # noqa: BLE001 — never block a send on the humanizer
            _log.exception("humanize failed; sending draft as-is")
            return draft
        out = (out or "").strip()
        # drop a leading meta/preamble line if the model added one
        # ("Here's that in your voice:", "I'll rewrite...", etc.)
        lines = [ln for ln in out.splitlines()]
        if len(lines) > 1 and re.match(
            r"^(here'?s?|sure|okay|i'?ll|got it|rewritten|in your voice|this is)\b",
            lines[0].strip(), re.I,
        ):
            out = "\n".join(lines[1:]).strip()
        out = out.strip().strip('"').strip()
        # Final safety net: scrub any surviving AI tell the user's own draft did
        # not already use. Whole words only (see _tell_pattern) and only the
        # self-contained discourse moves (see _SAFE_TO_DELETE), because this
        # deletes text from a message about to be sent under the user's name and
        # the prompt two dozen lines up promises to preserve its meaning EXACTLY.
        # Everything else on the tells list is handled by the MODEL via
        # _TELLS_GUIDE, which can rephrase where this loop can only cut.
        for tell, pattern in _SCRUB_TELLS:
            if tell.lower() not in draft.lower():
                out = pattern.sub("", out)
        return out or draft


async def _run(brain, fn, *args):
    """Run a blocking helper off the loop via the brain's client executor.

    Humanizer isn't given the TaskManager, so use asyncio's default executor.
    """
    import asyncio
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, fn, *args)
