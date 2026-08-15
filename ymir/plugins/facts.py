"""Long-term facts memory — the durable knowledge Ymir keeps about you.

Two ways facts land in the store:

  1. Explicit — you text "remember that my sister's birthday is March 3" (or
     "note that …", or "forget …"). The brain.gate() catches the prefix and
     routes it here as intent "memory_write". These are pinned, confidence 1.0,
     and never overwritten by the background extractor.

  2. Extracted — a periodic scheduler job skims recent conversation per chat
     and asks the claude-code brain to distill any durable, non-transient
     facts (preferences, relationships, standing details), upserting each with
     source="extracted". These yield to any explicit/pinned fact on the same
     (subject, predicate) key.

Rendered facts are injected into the system prompt on every chat/agent call
(see Brain._with_facts), so Ymir answers with what it already knows about you.
They are ordered by cheap keyword relevance to the current message, and when
the char budget runs out whole facts are dropped with a stated count — never a
mid-line truncation. (Injection is suppressed entirely for WebFetch-capable
agent loops: private data must not meet an agent-chosen outbound GET.)

config.json extras block:
    "facts": {
        "enabled": true,
        "extract_every_hours": 6
    }
"""

from __future__ import annotations

import json
import math
import time

from .. import log
from ..brain import BrainError, failure_sentence
from ..config import DATA
from ..events import Message, Reply
from ..integrity import load_json_state
from ..memory import is_corrections_phrase
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.facts")

# how many recent turns per chat the extractor reads
_EXTRACT_WINDOW = 40
_DEFAULT_CHAT_CAP = 4
_MAX_CHAT_CAP = 20
STATE = DATA / "facts_extract_state.json"

_SAVE_SYSTEM = (
    "You extract ONE durable fact from a short instruction the user gave their"
    " personal assistant. Turn it into a subject/predicate/value triple.\n"
    "- subject: who/what the fact is about (default \"user\" if it's about them)\n"
    "- predicate: the relation, a short lowercase phrase (e.g. \"prefers\","
    " \"birthday is\", \"works at\", \"allergic to\")\n"
    "- value: the concrete detail\n"
    'Reply with ONLY a JSON object: {"subject": "...", "predicate": "...", "value": "..."}'
)

_EXTRACT_SYSTEM = (
    "You maintain long-term memory for a personal assistant. From the recent"
    " conversation below, extract durable facts worth remembering across"
    " sessions: stable preferences, relationships, personal details, standing"
    " logistics. IGNORE transient chatter, one-off task requests, questions,"
    " and anything time-bound to this moment. Prefer few high-quality facts"
    " over many.\n"
    "For each fact use subject/predicate/value (subject \"user\" when it's about"
    " the user). Reply with ONLY a JSON array, e.g.\n"
    '[{"subject":"user","predicate":"prefers","value":"metric units"}]\n'
    "If there is nothing durable, reply with []."
)


class FactsPlugin(Plugin):
    name = "facts"
    intents = ("memory_write",)
    description = (
        "Save or forget a long-term fact about the user (\"remember that …\","
        " \"note that …\", \"forget …\")."
    )
    timeout = 120.0

    def _cfg(self, ctx: Context) -> dict:
        c = ctx.extras.get("facts", {})
        if not isinstance(c, dict):
            c = {}
        enabled = c.get("enabled", True)
        if not isinstance(enabled, bool):
            enabled = True
        try:
            every = float(c.get("extract_every_hours", 6))
        except (TypeError, ValueError):
            every = 6.0
        if not math.isfinite(every) or every <= 0:
            every = 6.0
        try:
            chat_cap = int(c.get("extract_chat_cap", _DEFAULT_CHAT_CAP))
        except (TypeError, ValueError):
            chat_cap = _DEFAULT_CHAT_CAP
        return {
            "enabled": enabled,
            "extract_every_hours": every,
            "extract_chat_cap": min(_MAX_CHAT_CAP, max(1, chat_cap)),
        }

    # ------------------------------------------------------------- save/forget

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = self._cfg(ctx)
        if not cfg["enabled"]:
            return Reply(text="Long-term memory is turned off in config.")

        op = (params.get("op") or "save").lower()
        text = (params.get("text") or "").strip()
        if not text:
            return Reply(text="Remember what? Tell me the fact.")

        if op == "forget":
            return await self._forget(msg, text, ctx)
        return await self._save(msg, text, ctx)

    async def _save(self, msg: Message, text: str, ctx: Context) -> Reply:
        try:
            out = await ctx.brain.chat(
                f"Instruction: {text}",
                system=_SAVE_SYSTEM,
                max_tokens=256,
            )
        except Exception as e:  # noqa: BLE001
            # The traceback stays in the log. What he gets is why the model
            # call failed, in his terms, because a quota wait and an expired
            # login need different things from him.
            _log.exception("fact extraction call failed")
            return Reply(
                text="⚠️ I couldn't work that into a fact, so nothing was"
                     f" saved. {failure_sentence(e)}"
            )

        triple = ctx.brain._extract_json(out) or {}
        subject = str(triple.get("subject") or "").strip()
        predicate = str(triple.get("predicate") or "").strip()
        value = str(triple.get("value") or "").strip()
        if not (subject and predicate and value):
            return Reply(text="I couldn't turn that into a clean fact. Try rephrasing it.")

        ctx.memory.upsert_fact(
            msg.chat_id, subject, predicate, value,
            confidence=1.0, source="explicit", pinned=True,
        )
        _log.info("saved fact %s", log.kv(chat=msg.chat_id[:24], subject=subject))
        return Reply(text=f"✅ Got it — remembered: {subject} {predicate} {value}.")

    async def _forget(self, msg: Message, text: str, ctx: Context) -> Reply:
        # brain.gate() sends EVERY "forget …" here, including ones aimed at
        # learned lessons — so this path has to be able to drop a lesson too,
        # otherwise auto-captured corrections would be unremovable by the
        # natural phrasing.
        if is_corrections_phrase(text):
            n = ctx.memory.forget_learning(source="correction")
            return Reply(text=f"✅ Dropped {n} auto-captured correction"
                              f"{'s' if n != 1 else ''}.")

        existing = ctx.memory.facts(msg.chat_id)
        if not existing:
            n = ctx.memory.forget_learning(text)
            if n:
                return Reply(text=f"✅ Forgot {n} lesson{'s' if n != 1 else ''} "
                                  f"matching “{text}”.")
            return Reply(text="Nothing to forget — I don't have any saved facts yet.")

        listing = "\n".join(
            f"{f['id']}: {f['subject']} {f['predicate']} {f['value']}" for f in existing
        )
        try:
            out = await ctx.brain.chat(
                f"Saved facts:\n{listing}\n\nThe user wants to forget: {text}\n"
                'Reply with ONLY JSON: {"id": <matching id or null>}.',
                system=(
                    "Pick the single saved fact the user wants deleted, by its id."
                    " If none clearly matches, return null."
                ),
                max_tokens=128,
            )
            picked = ctx.brain._extract_json(out) or {}
            fid = picked.get("id")
        except Exception:  # noqa: BLE001
            fid = None

        if fid is not None:
            try:
                fid = int(fid)
            except (TypeError, ValueError):
                fid = None

        n = 0
        if fid is not None:
            n = ctx.memory.forget_fact(msg.chat_id, fact_id=fid)
        if n == 0:
            # fall back to a subject match on the raw phrase
            n = ctx.memory.forget_fact(msg.chat_id, subject=text)
        if n == 0:
            # last resort: it may be a learned lesson, not a fact
            n = ctx.memory.forget_learning(text)
            if n:
                return Reply(text=f"✅ Forgot {n} lesson{'s' if n != 1 else ''} "
                                  f"matching “{text}”.")
            return Reply(text="I couldn't find a matching fact to forget.")
        return Reply(text=f"✅ Forgotten ({n} fact{'s' if n != 1 else ''} removed).")

    # ------------------------------------------------------- background extract

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not cfg["enabled"]:
            _log.info("facts feature disabled — extractor idle")
            return

        async def job():
            await self._extract_all(ctx)

        ctx.scheduler.register(
            "facts_extract", job, every_hours=cfg["extract_every_hours"]
        )

    async def _extract_all(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        cursors = self._load_cursors()
        processed = 0
        # Inspect a bounded recent set, then stop as soon as this run's small
        # budget is consumed. This lets unchanged chats fall through without
        # turning the pass into a full-memory scan.
        for chat in ctx.memory.recent_chats(limit=_MAX_CHAT_CAP):
            chat_id = str(chat.get("chat_id") or "")
            source = str(chat.get("source") or "").lower()
            if not chat_id or source.startswith("guest") or chat_id.startswith("guest:"):
                continue
            try:
                last_ts = float(chat.get("last_ts") or 0.0)
            except (TypeError, ValueError):
                last_ts = 0.0
            cursor = cursors.get(chat_id, 0.0)
            if cursor and (not last_ts or last_ts <= cursor):
                continue
            try:
                await self._extract_chat(ctx, chat_id)
            except BrainError:
                # A provider-wide failure makes the remaining calls doomed.
                # Let the scheduler record one incident and back the job off.
                raise
            except Exception:  # noqa: BLE001 — a bad chat must not stop the rest
                _log.exception("fact extraction failed for %s", chat_id[:24])
                continue
            cursors[chat_id] = last_ts or time.time()
            self._save_cursors(cursors)
            processed += 1
            if processed >= cfg["extract_chat_cap"]:
                break

    @staticmethod
    def _load_cursors() -> dict[str, float]:
        loaded, status = load_json_state(STATE, expect=dict, label="facts extraction")
        if status != "ok":
            return {}
        cursors: dict[str, float] = {}
        for chat_id, value in loaded.items():
            try:
                cursor = float(value)
            except (TypeError, ValueError):
                continue
            if isinstance(chat_id, str) and chat_id and math.isfinite(cursor) and cursor >= 0:
                cursors[chat_id] = cursor
        return cursors

    @staticmethod
    def _save_cursors(cursors: dict[str, float]) -> None:
        try:
            write_json_atomic(STATE, cursors, sort_keys=True)
        except OSError as e:
            # Losing the cursor only means a bounded chat may be reprocessed;
            # it must not turn a successful model call into a job failure.
            _log.warning("facts extraction cursor persist failed: %s", e)

    async def _extract_chat(self, ctx: Context, chat_id: str) -> None:
        history = ctx.memory.history(chat_id, limit=_EXTRACT_WINDOW)
        if not history:
            return
        convo = "\n".join(
            f"{m['role']}: {str(m['content'])[:400]}" for m in history
        )
        # claude-code brain call (agentic backend on the Max plan).
        # tools=[] means NO tools: the prompt embeds raw recent conversation
        # (untrusted text), so this pass must never get Read/Glob/Grep or any
        # browse tool. brain.agent honors the empty list (it does NOT fall back
        # to the default toolset — pinned by tests/test_brain_tools.py).
        out = await ctx.brain.agent(
            f"Recent conversation:\n{convo}",
            system=_EXTRACT_SYSTEM,
            tools=[],
            thinking=False,  # background extraction pass, skip extended thinking
        )
        arr = self._extract_array(out)
        saved = 0
        for item in arr:
            if not isinstance(item, dict):
                continue
            subject = str(item.get("subject") or "").strip()
            predicate = str(item.get("predicate") or "").strip()
            value = str(item.get("value") or "").strip()
            if not (subject and predicate and value):
                continue
            if ctx.memory.upsert_fact(
                chat_id, subject, predicate, value,
                confidence=0.6, source="extracted", pinned=False,
            ):
                saved += 1
        if saved:
            _log.info("extracted facts %s", log.kv(chat=chat_id[:24], saved=saved))

    @staticmethod
    def _extract_array(text: str) -> list:
        """Pull the first JSON array out of possibly-fenced model output."""
        import re

        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return []
        return data if isinstance(data, list) else []
