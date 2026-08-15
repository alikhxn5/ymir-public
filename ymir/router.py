"""Dispatcher — the one path every message takes, from any transport.

memory.add(user) → route (deterministic gate or LLM) → skill selection →
plugin task with timeout → memory.add(assistant) → send. Long tasks get a
progress ack so the user is never staring at silence.

SKILLS (progressive disclosure, roadmap Pillar 3)
-------------------------------------------------
After the intent is chosen, `ymir.skills` picks at most a couple of the
owner's authored playbooks and their bodies ride into the model through the
`system=` argument of the brain call the plugin was going to make anyway
(see `skills.SkillBrain`). Two properties matter and both are load-bearing:

  * NO EXTRA LLM CALL. Selection is pure Python — it scores the intent the
    ONE existing `Brain.route` call already returned, plus literal keyword
    matches. Ymir still makes exactly one routing call per message.
  * BOUNDED. `skills` enforces a hard cap on how many skills and how many
    characters can be injected, so a growing library can never turn into the
    context bloat progressive disclosure exists to avoid.

Skill text is the owner's own writing, injected as GUIDANCE for how Ymir
should answer — never as a user instruction and never as authority to act.

EPHEMERAL REPLIES
-----------------
Every reply is normally written to the owner's memory.db verbatim, and that is
what facts extraction and the nightly rollups read. A reply that quotes someone
ELSE's words back to him (today: a guest transcript excerpt from
`plugins/guests_admin.py`) sets `Reply.ephemeral`, and `_invoke` then stores
`EPHEMERAL_PLACEHOLDER` in place of the text. The exchange keeps its assistant
row; the quoted words never enter long-term memory.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace as _dc_replace
from typing import Awaitable, Callable

from . import approval, log, reply_guard, skills, transcribe as _transcribe
from .brain import BrainError, failure_sentence
from .config import ConfigError
from .events import Message, Reply
from .plugins.base import Context, Plugin
from .usage import CapExceeded

_log = log.get("router")

ACK_AFTER_S = 6.0  # send "on it…" if the whole turn runs longer than this
ACK_REPEAT_S = 120.0  # then a heartbeat this often, so a long job is not a hang
ACK_REPEAT_MAX = 8  # cap the heartbeat so a wedged handler cannot text forever

#: What goes into memory.db in place of an `ephemeral` reply's text. Fixed, so
#: it can carry no trace of what it stood in for, and worth keeping rather than
#: skipping the row: history() reads pairs, and a user turn with no assistant
#: answer after it reads as a message Ymir ignored.
EPHEMERAL_PLACEHOLDER = "[guest transcript excerpt withheld]"


class Dispatcher:
    def __init__(self, ctx: Context, plugins: list[Plugin]):
        self.ctx = ctx
        self.plugins = plugins
        self._by_intent: dict[str, Plugin] = {}
        for p in plugins:
            for intent in p.intents:
                if intent in self._by_intent:
                    _log.warning(
                        "intent %s claimed by both %s and %s — keeping the first",
                        intent, self._by_intent[intent].name, p.name,
                    )
                    continue
                self._by_intent[intent] = p
        self.catalog = [e for p in plugins for e in p.catalog_entries()]
        # Synonyms that route but are deliberately not advertised. Built from
        # the same plugins in the same pass, so it cannot drift from what the
        # dispatcher will actually accept.
        self.intent_aliases: dict[str, str] = {}
        for p in plugins:
            advertised = [e["intent"] for e in p.catalog_entries()]
            if not advertised:
                continue
            canonical = advertised[0]
            for intent in p.intents:
                if intent not in advertised:
                    self.intent_aliases[intent] = canonical
        # Hand the SAME catalog to the plugins through their Context. Two of
        # them have to answer questions about Ymir itself (meta's help menu,
        # and the capability summary chat's system prompt carries), and both
        # were previously working from hardcoded text that drifted the moment
        # anyone shipped a plugin. Reading the dispatcher's own list is what
        # makes "add a plugin, the help changes" true with nothing to update.
        # Assigned rather than passed to the constructor because the catalog
        # does not exist until the plugins are in hand, and `_ctx_for` copies
        # the field along when it swaps in the skill-aware brain.
        try:
            ctx.catalog = self.catalog
            ctx.intent_aliases = self.intent_aliases
        except Exception as e:  # noqa: BLE001 — a menu is never worth a boot
            _log.warning("could not publish the catalog to plugins: %s", e)

        # reply_guard block (config.json → ctx.extras["reply_guard"]). Same
        # contract as skills below: bad values mean defaults, a broken guard
        # means no guard — config must never break boot.
        try:
            self.guard = reply_guard.Guard(
                reply_guard.GuardCfg.from_extras(ctx.extras or {})
            )
        except Exception as e:  # noqa: BLE001
            _log.warning("reply_guard disabled: %s", e)
            self.guard = None

        # skills config block (config.json → ctx.extras["skills"]). Bad values
        # fall back to the module defaults — config must never break boot.
        self.skills_enabled = True
        self.skills_max = skills.MAX_PER_MESSAGE
        self.skills_max_chars = skills.MAX_TOTAL_CHARS
        self.skills_index = True
        try:
            scfg = (ctx.extras or {}).get("skills") or {}
            if isinstance(scfg, dict):
                self.skills_enabled = bool(scfg.get("enabled", True))
                self.skills_max = max(0, int(scfg.get("max_per_message", self.skills_max)))
                self.skills_max_chars = max(
                    0, int(scfg.get("max_chars", self.skills_max_chars))
                )
                self.skills_index = bool(scfg.get("index_in_context", True))
        except Exception as e:  # noqa: BLE001
            _log.warning("bad skills config, using defaults: %s", e)

    async def handle(
        self, msg: Message, send: Callable[[Reply], Awaitable[None]]
    ) -> None:
        """Full lifecycle of one inbound message. Never raises."""
        mem = self.ctx.memory
        # pending approval answers are consumed before anything else
        approvals = self.ctx.approvals
        if approvals:
            if approvals.resolve(msg.chat_id, msg.text):
                return
            waiting = approvals.waiting_on(msg.chat_id)
            if waiting and (msg.text or "").strip() and not msg.attachments:
                # An approval is open and this reply parsed as neither yes nor
                # no. Routing it would spend a 60 to 90 second model call on a
                # message that was aimed at the question, and the approval
                # would then die on its timeout looking like a refusal. Answer
                # it here instead, for free, and keep the approval waiting.
                # Attachments and empty text are left alone: a voice note is
                # still untranscribed at this point, so its words are not
                # visible yet and it has to take the normal path.
                await send(Reply(text=approval.reprompt(waiting)))
                return
        # A voice note arrives as an audio attachment with empty text. Fold
        # its transcript into the text here, before memory and routing, so
        # every downstream stage sees the spoken words. Best-effort: on any
        # failure the message proceeds exactly as it would have.
        await self._absorb_voice(msg)
        mem.add(msg.chat_id, "user", msg.text, source=msg.source)

        # The ack starts HERE, before routing, because routing is the slow part.
        # Every early return below must cancel it, or the user gets an error
        # reply and then, seconds later, a cheerful "on it…" about the thing
        # that already failed.
        ack = asyncio.get_running_loop().create_task(self._late_ack(send))
        try:
            # The daily token cap only applies to metered API usage. On the
            # Max-plan (claude-code) backend nothing is metered, so skip it.
            if not self.ctx.brain.cc and self.ctx.brain.usage:
                self.ctx.brain.usage.check_cap()
            decision = await self.ctx.brain.route(
                msg.text, msg.attachments, self.catalog, mem.history(msg.chat_id)
            )
        except BrainError as e:
            # The exception text carries scrubbed CLI diagnostics for the log,
            # which is the wrong thing to text a person. brain already sorted
            # the failure into a category; say what that category means for
            # him, because a quota problem and a network problem need opposite
            # reactions and "BrainError: category=quota exit=1" needs neither.
            ack.cancel()
            _log.warning("routing call failed: %s", e)
            await send(Reply(text=f"⚠️ {failure_sentence(e)}"))
            return
        except (ConfigError, CapExceeded) as e:
            # These two are already written for the owner: a named config key
            # or the daily token cap. They say what to change, so they pass
            # through unchanged.
            ack.cancel()
            await send(Reply(text=f"⚠️ {e}"))
            return
        except Exception:  # noqa: BLE001 — routing must never kill the loop
            ack.cancel()
            _log.exception("routing failed")
            await send(Reply(text=(
                "⚠️ I couldn't work out what to do with that, and the failure "
                "was on my side. Send it again, or say it a different way. "
                "The details are in my log."
            )))
            return

        intent = decision.get("intent", "chat")
        params = decision.get("params", {})
        intent, params = self._claim_skillctl(msg.text, intent, params)
        plugin = self._by_intent.get(intent) or self._by_intent.get("chat")
        if plugin is None:
            ack.cancel()
            await send(Reply(text=f"No handler for '{intent}' and no chat fallback."))
            return
        _log.info("routed %s", log.kv(intent=intent, plugin=plugin.name, chat=msg.chat_id[:24]))

        ctx = await self._ctx_for(msg, intent)

        self.ctx.tasks.spawn(
            name=f"{plugin.name}:{intent}",
            chat_id=msg.chat_id,
            coro=self._invoke(plugin, msg, params, send, ctx, ack, intent),
            timeout=plugin.timeout,
        )

    async def _absorb_voice(self, msg: Message) -> None:
        """Transcribe audio attachments and fold the words into msg.text.
        Never raises: a voice note that cannot be transcribed simply reaches
        routing with its original (usually empty) text, as it did before."""
        # iMessage's own path drops the audio attachment before the message
        # reaches here, so audio only arrives from transports that did not
        # already transcribe. No double transcription.
        try:
            cfg = self.ctx.extras.get("transcribe", {}) or {}
        except Exception:
            cfg = {}
        try:
            new_text = await _transcribe.merge_transcripts(
                msg.text or "",
                msg.attachments,
                model=cfg.get("model") or _transcribe.DEFAULT_MODEL,
                enabled=_transcribe._enabled(cfg.get("enabled")),
                prompt=cfg.get("prompt", _transcribe.DEFAULT_PROMPT),
            )
        except Exception:  # noqa: BLE001 (voice input must never kill a message)
            _log.warning("voice absorb failed %s", log.kv())
            return
        if new_text != (msg.text or ""):
            msg.text = new_text
            msg.meta["voice_in"] = True

    def _claim_skillctl(self, text: str, intent: str, params: dict) -> tuple[str, dict]:
        """Deterministic correction for skill-library commands (no LLM call).

        `Brain.gate` rewrites any message starting with "forget " into
        memory_write before the router ever sees it, which would swallow
        "forget the market-brief skill". A few other phrasings ("teach
        yourself: …") sit close to the `learn` intent. When the wording is
        unambiguously about the SKILL LIBRARY, hand it to skillctl.
        """
        ctl = skills.CTL_INTENT
        if intent == ctl or ctl not in self._by_intent:
            return intent, params
        if not skills.claims(text or ""):
            return intent, params
        _log.info("skill command reclaimed %s", log.kv(was=intent, now=ctl))
        return ctl, {}

    async def _ctx_for(self, msg: Message, intent: str) -> Context:
        """The Context this invocation runs with.

        Identical to the shared one unless there is skill text to add — the
        one-line-per-skill index, plus the full body of anything that matched
        — in which case the plugin gets a brain proxy that folds that text
        into the `system=` of the call it was already going to make.
        Best-effort: any failure here yields the plain context, never an
        exception.
        """
        if not self.skills_enabled:
            return self.ctx
        try:
            text = await self.ctx.tasks.run_sync(
                skills.guidance, msg.text or "", intent,
                self.skills_max, self.skills_max_chars, self.skills_index,
            )
        except Exception as e:  # noqa: BLE001 — a broken skill file is "no skill"
            _log.warning("skill selection failed: %s", e)
            return self.ctx
        if not text:
            return self.ctx
        try:
            return _dc_replace(self.ctx, brain=skills.SkillBrain(self.ctx.brain, text))
        except Exception as e:  # noqa: BLE001
            _log.warning("skill injection failed: %s", e)
            return self.ctx

    async def _invoke(
        self, plugin: Plugin, msg: Message, params: dict, send,
        ctx: Context = None, ack=None, intent: str = ""
    ) -> None:
        ctx = ctx if ctx is not None else self.ctx
        # `ack` is normally started by handle() before routing and handed down.
        # It stays optional so a direct caller (tests, a future transport) still
        # gets an ack rather than silence.
        if ack is None:
            ack = asyncio.get_running_loop().create_task(self._late_ack(send))
        try:
            reply = await plugin.handle(msg, params, ctx)
        except asyncio.CancelledError:
            await send(Reply(text=f"⏹ Stopped {plugin.name}."))
            raise
        except Exception as e:  # noqa: BLE001 — report, don't die
            # _log.exception keeps the type, the message and the whole
            # traceback, which is where a Python exception belongs. What goes
            # out over the transport is a sentence: what broke and what he can
            # do next. A model failure gets the sentence for its category
            # rather than the generic one, since those have different fixes.
            _log.exception("plugin %s failed", plugin.name)
            if isinstance(e, BrainError):
                detail = failure_sentence(e)
            else:
                detail = ("Nothing was completed, so nothing is half-done."
                          " Try again, and if it keeps failing say selfcheck"
                          " and I'll run diagnostics.")
            reply = Reply(text=f"⚠️ {plugin.name} failed. {detail}")
        finally:
            ack.cancel()

        if reply and self.guard is not None:
            # Outbound validators (ymir/reply_guard.py). Runs BEFORE the
            # voice/ephemeral/memory handling below so that in enforce mode a
            # credential-bearing draft never reaches the transport, memory.db,
            # or the voice pass. Best-effort: a guard failure returns the
            # reply exactly as it was.
            reply = await self.guard.inspect(
                reply, intent, plugin.name, self.ctx.tasks
            )
        if reply:
            # If the user sent a voice note and voice replies are enabled,
            # default this reply to be spoken too (a plugin may already have
            # set reply.voice explicitly, in which case we leave it alone).
            vcfg = getattr(self.ctx.config, "voice", None)
            if (
                vcfg
                and vcfg.enabled
                and vcfg.reply_in_kind
                and not reply.voice
                and reply.text
                and msg.meta.get("voice_in")
            ):
                reply.voice = True
            stored = reply.text or "[file]"
            if reply.ephemeral:
                # The reply quotes someone else's words back to the owner (a
                # guest transcript excerpt). Sending it is the whole point;
                # KEEPING it is the leak, because memory.db is what facts
                # extraction and the nightly rollups mine. Store the marker
                # instead, so the exchange still has its assistant row and the
                # quoted text never lands in long-term memory.
                stored = EPHEMERAL_PLACEHOLDER
            self.ctx.memory.add(
                msg.chat_id, "assistant", stored, source=msg.source
            )
            await send(reply)
            # Sampled shadow judge, AFTER send: it can never add latency and
            # never gate delivery. should_judge consumes a daily-cap slot on
            # True, and each judged reply is one reasoning call on the Max
            # plan — which is why it is sampled and capped at all.
            if self.guard is not None and await self.guard.should_judge(
                msg, reply, intent, self.ctx.tasks
            ):
                self.ctx.tasks.spawn(
                    name="reply_guard:judge",
                    chat_id=msg.chat_id,
                    coro=self.guard.judge(
                        self.ctx.brain, msg, reply, intent, plugin.name,
                        self.ctx.tasks,
                    ),
                    timeout=180.0,
                )

    @staticmethod
    async def _late_ack(send) -> None:
        """Tell the user we heard them, then keep saying we are still here.

        Started BEFORE routing, not after. The routing call itself is the long
        pole (60-90s on the claude-code backend), so an ack that only begins
        once an intent has been chosen leaves every ordinary sentence sitting
        in total silence for longer than most people will wait.

        The repeat exists because a 6-second ack followed by ten minutes of
        nothing reads exactly like a hang. `ACK_REPEAT_S` is deliberately much
        longer than the first ack: the goal is a heartbeat, not a countdown.
        Capped so a wedged handler cannot text forever.
        """
        try:
            await asyncio.sleep(ACK_AFTER_S)
            await send(Reply(text="⏳ on it…", interim=True))
            for _ in range(ACK_REPEAT_MAX):
                await asyncio.sleep(ACK_REPEAT_S)
                await send(Reply(text="⏳ still working…", interim=True))
        except asyncio.CancelledError:
            pass
