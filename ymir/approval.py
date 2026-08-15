"""Approval gates — YES/NO confirmation for risky actions, any transport.

A plugin calls `await ctx.approvals.ask(chat_id, prompt, ctx.notify)`;
the user's next yes/no in that chat resolves it. Fail-safe: silence or
anything ambiguous is a NO.

WHAT COUNTS AS AN ANSWER
------------------------
People do not answer a yes/no question with the word "yes". They answer with
"ok", "sure", "go ahead", "yep do it", or a thumbs up. The vocabulary below
accepts those, and `_classify` is the one place that decides. Two rules shape
it and both are deliberate:

  * NO is wider than YES. A wrong YES runs something nobody approved; a wrong
    NO only cancels, and the person can ask again. So anything close to a
    refusal is taken as a refusal, while YES takes only the unambiguous forms.
  * Anything the vocabulary does not recognise is NOT an answer and NOT a new
    message either. `waiting_on` lets the dispatcher see that an approval is
    still open and send `reprompt` instead of routing, which costs a 60 to 90
    second model call and leaves the approval to die on its timeout.

A timeout says so in its own words (`EXPIRED`) rather than sharing the caller's
cancellation text, because "I stopped waiting" and "you said no" are different
facts and the person on the other end has to be able to tell them apart.

Every ask() is audited (ymir.audit): one row for the request, one for the
outcome (granted / denied / timeout / superseded), both linked by a short
approval id. The id of the most recent ask() is exposed as ``last_id`` so a
caller can stamp its own audit rows with the approval linkage:

    ok = await ctx.approvals.ask(chat_id, prompt, ctx.notify)
    approval_id = ctx.approvals.last_id   # linkage for the caller's audit row
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass

from . import log
from .audit import emit
from .events import Reply

_log = log.get("approval")

# The words that mean yes or no on their own. Written as plain alternations so
# the whole vocabulary is readable in one screen and adding a phrasing is a
# one-word edit; tests/test_approval.py pins every entry both ways.
_YES_WORDS = (
    r"yes|yeah|yea|yep|yup|ya|y|ok|okay|sure|sure thing|"
    r"approved|approve|confirmed|confirm|proceed|affirmative|"
    r"do it|do that|go ahead|go for it|send it|ship it|please do|"
    r"sounds good|looks good|lgtm|let's do it|lets do it"
)
_NO_WORDS = (
    r"no|nope|nah|naw|n|cancel|cancelled|stop|abort|deny|denied|negative|"
    r"don't|dont|do not|never mind|nevermind|forget it|hold off|"
    r"not now|not yet|skip it|leave it"
)

# What may trail an answer without changing it: "yes please", "yep do it",
# "no thanks", "cancel that". Anything else after the answer word means the
# message is a sentence rather than an answer, and a sentence gets reprompted.
_COURTESY = r"(?:[\s,]+(?:please|thanks|thank you|do it|go ahead|then|it|that))*"

# Trailing punctuation is noise. A QUESTION MARK is not: "ok?" and "yes?" are
# the person asking something, not answering, so a question mark disqualifies
# the message and they get the reprompt instead of an execution.
_PUNCT = r"[\s.,!]*"

# A leading "ok"/"okay" is filler in front of the real answer ("ok do it",
# "okay, cancel"). "ok" standing alone is still a yes, because the alternation
# above carries it as a word in its own right.
_FILLER = r"(?:ok(?:ay)?[\s,.!]+)?"

_YES = re.compile(rf"^{_PUNCT}{_FILLER}(?:{_YES_WORDS}){_COURTESY}{_PUNCT}$", re.I)
_NO = re.compile(rf"^{_PUNCT}{_FILLER}(?:{_NO_WORDS}){_COURTESY}{_PUNCT}$", re.I)

# Emoji answers. A tapped thumb is the shortest yes there is, and on a
# yes/no prompt it is not ambiguous. Skin-tone modifiers and the variation
# selector are dropped first so 👍🏿 and ✅️ read as 👍 and ✅.
_YES_EMOJI = frozenset("👍👌✅✔")
_NO_EMOJI = frozenset("👎❌🚫🛑")
# Written as escapes because they are invisible in a source file: U+FE0F is
# the emoji variation selector and the rest are the five skin tones.
_MODIFIERS = "\ufe0f\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"
# What may surround a bare emoji answer. No question mark, for the same reason
# it is missing from _PUNCT: "👍?" is not someone agreeing.
_NOISE = " \t\n\r.,!"

#: Sent to the chat when an approval dies of silence. Deliberately not the
#: caller's cancellation wording: the caller says the same "Cancelled" for a
#: real NO, and someone who never saw the question needs to know the difference
#: between a refusal they made and a question that expired unanswered.
EXPIRED = ("⌛ No answer, so I let this expire and did nothing: {prompt}\n"
           "That is a timeout, not a no. Ask again if you still want it.")

#: Sent when an approval is open and the reply parsed as neither yes nor no.
#: Consuming the message here is the point: routing it would spend a full
#: model call on a message that was trying to answer a question.
REPROMPT = ("⚠ I still need a yes or a no on this: {prompt}\n"
            "Reply YES to proceed or NO to cancel. Nothing has happened yet.")


# Routing tags a UI adds on the person's behalf. The web UI's control
# composer (webui/app.js sendControl) sends every message as "mac: <what they
# typed>" so the router hands it to the device plugin. The tag is invisible to
# whoever is typing — they see only their own "YES" in the box — but the
# patterns below are anchored at ^, so a tagged answer parsed as a sentence and
# an approval opened from that surface could be neither granted NOR cancelled.
# It could only die on its 120s timeout, which is exactly what happened on
# 2026-08-13: six answers, six reprompts, no way out.
#
# The tuple is a closed literal on purpose. A general "drop everything before
# the first colon" rule would also swallow the subject of a sentence and turn
# "delete everything: yes" into a bare YES.
_UI_PREFIXES = ("mac:",)


def _strip_ui_prefix(text: str) -> str:
    """Remove a leading UI routing tag, if one of the known tags is present."""
    out = (text or "").lstrip()
    for prefix in _UI_PREFIXES:
        if out[:len(prefix)].lower() == prefix:
            return out[len(prefix):].lstrip()
    return out


def _classify(text: str) -> bool | None:
    """Read one message as a yes (True), a no (False), or neither (None).

    Pure Python on the dispatcher's hot path: every inbound message runs
    through this, so it must never touch the model or the disk.
    """
    stripped = "".join(c for c in _strip_ui_prefix(text) if c not in _MODIFIERS)
    yes_emoji = any(c in _YES_EMOJI for c in stripped)
    no_emoji = any(c in _NO_EMOJI for c in stripped)
    if yes_emoji and no_emoji:
        return None  # a thumb in each direction is not an answer
    words = "".join(
        c for c in stripped if c not in _YES_EMOJI and c not in _NO_EMOJI
    )
    # NO is tested first so a message that somehow satisfies both patterns
    # cancels rather than executes.
    if _NO.match(words):
        return False
    if _YES.match(words):
        return True
    if not words.strip(_NOISE):
        # Nothing but an emoji and punctuation, so the emoji IS the answer.
        # An emoji glued to words that did not parse ("👍 but only the first
        # one") is not, and falls through to the reprompt.
        if no_emoji:
            return False
        if yes_emoji:
            return True
    return None


def reprompt(prompt: str) -> str:
    """The message that consumes a reply which answered neither way."""
    return REPROMPT.format(prompt=prompt)


@dataclass
class _Pending:
    """One open approval. The prompt is kept alongside the future because the
    reprompt has to restate WHICH action is waiting; a bare future cannot."""

    fut: asyncio.Future
    prompt: str


class Approvals:
    def __init__(self):
        self._pending: dict[str, _Pending] = {}
        # Audit linkage id of the most recent ask() — callers may read this
        # right after ask() returns to reference the approval in their own
        # audit rows. Best-effort convenience, not a synchronization primitive.
        self.last_id: str = ""

    def resolve(self, chat_id: str, text: str) -> bool:
        """Called by the dispatcher on every inbound message. Returns True if
        the message was consumed as an approval answer."""
        entry = self._pending.get(chat_id)
        if not entry or entry.fut.done():
            return False
        answer = _classify(text)
        if answer is None:
            # Not an answer. The approval keeps waiting; the dispatcher asks
            # again (see waiting_on) rather than routing this as a new message.
            return False
        entry.fut.set_result(answer)
        return True

    def waiting_on(self, chat_id: str) -> str:
        """The prompt of the approval still open in this chat, or "" if none.

        The dispatcher calls this after `resolve` declines a message, so it can
        answer the person instead of paying for a routing call on a reply that
        was aimed at the pending question.
        """
        entry = self._pending.get(chat_id)
        if not entry or entry.fut.done():
            return ""
        return entry.prompt

    async def ask(
        self, chat_id: str, prompt: str, notify, timeout: float = 120.0,
        actor: str = "plugin",
    ) -> bool:
        approval_id = uuid.uuid4().hex[:12]
        self.last_id = approval_id
        # Audit the REQUEST before anything is sent; emit() is best-effort and
        # never raises, so a broken audit store cannot block an approval.
        emit(actor=actor, action="approval.request", target=chat_id,
             args={"prompt": prompt}, approval_id=approval_id)
        prior = self._pending.get(chat_id)
        if prior and not prior.fut.done():
            prior.fut.cancel()
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[chat_id] = _Pending(fut=fut, prompt=prompt)
        await notify(chat_id, Reply(text=f"⚠ {prompt}\nReply YES to proceed, NO to cancel."))
        try:
            granted = await asyncio.wait_for(fut, timeout=timeout)
            emit(actor="owner",
                 action="approval.granted" if granted else "approval.denied",
                 target=chat_id, result="ok" if granted else "failed",
                 approval_id=approval_id)
            return granted
        except asyncio.TimeoutError:
            _log.info("approval timed out %s", log.kv(chat=chat_id[:24]))
            emit(actor="owner", action="approval.timeout", target=chat_id,
                 result="failed", approval_id=approval_id)
            # Say that it expired, in words a refusal never uses. The caller
            # is about to report its own cancellation and cannot tell these
            # apart, so this is the only place the difference can be stated.
            # Best-effort: a transport that cannot deliver the notice must
            # still leave the fail-safe NO below intact.
            try:
                await notify(chat_id, Reply(text=EXPIRED.format(prompt=prompt)))
            except Exception:  # noqa: BLE001
                _log.warning("expiry notice undelivered %s", log.kv(chat=chat_id[:24]))
            return False
        except asyncio.CancelledError:
            # A newer ask() for the same chat superseded this one (fail-safe NO).
            _log.info("approval superseded %s", log.kv(chat=chat_id[:24]))
            emit(actor="owner", action="approval.superseded", target=chat_id,
                 result="failed", approval_id=approval_id)
            return False
        finally:
            # Pop only OUR future: a superseding ask() has already replaced
            # the dict entry with its own future, and popping unconditionally
            # would orphan that live approval (it could then only time out).
            entry = self._pending.get(chat_id)
            if entry is not None and entry.fut is fut:
                self._pending.pop(chat_id, None)
