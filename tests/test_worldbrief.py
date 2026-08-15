"""Recency tests for worldbrief — the brief that got this right and the one
place it could still go wrong.

worldbrief is the only brief that has always demanded per-item attribution AND
dating, which is why it never produced the "finished event reported as live"
failure that kinbrief did on 2026-07-30. What it lacked was any check:
the requirement was prose, graded by the generation that wrote the text.

So the fix here is shape, not policy. The date is now asked for in a fixed
place, and `_recency.strip_stale` reads it — in LENIENT mode, because this is
the owner's only world-news surface and a market trend is not a dated story:
an item that dates itself stale goes, an undated one stays. The watch path
gets the same treatment, because a watch line can sit in the digest queue for
up to 36h before it is flushed undated as "🌍 World digest".

Offline: no network, no `claude -p`, no state file writes. The brain is a fake.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_worldbrief -v
"""

from __future__ import annotations

import asyncio
import time
import unittest

from ymir import persona
from ymir.events import Reply
from ymir.plugins import _recency, worldbrief
from ymir.plugins.base import Context

TODAY = time.strftime("%A, %B %d, %Y")


def stamp(offset_days: int = 0, source: str = "Reuters") -> str:
    """The "(source, Mon DD)" stamp the brief now asks every line to end with."""
    when = time.localtime(time.time() + offset_days * 86400)
    return f"({source}, {time.strftime('%b %d', when)})"


class FakeTasks:
    async def run_sync(self, fn, *a, **kw):
        return fn(*a, **kw)


class FakeBrain:
    def __init__(self, reply="", cc=True):
        self.reply, self.cc, self.calls = reply, cc, []

    async def agent(self, prompt, system=None, tools=None, chat_id=None, **kw):
        self.calls.append({"prompt": prompt, "system": system})
        return self.reply

    async def chat(self, prompt, system=None, max_tokens=None, **kw):
        self.calls.append({"prompt": prompt, "system": system})
        return self.reply


class FakeIMessage:
    chat_identifier = "owner-chat"


class FakeConfig:
    imessage = FakeIMessage()


def ctx_for(reply="", cc=True, extras=None):
    async def notify(chat_id, reply_obj: Reply):
        pass
    return Context(config=FakeConfig(), brain=FakeBrain(reply, cc=cc),
                   memory=None, tasks=FakeTasks(), notify=notify,
                   extras=extras or {})


# --------------------------------------------------------------------------- #
# the live brief
# --------------------------------------------------------------------------- #

class LiveSystemPromptTest(unittest.TestCase):
    def system(self, good_news=False):
        return worldbrief._system_live(["https://x.test"], [], TODAY,
                                       good_news=good_news)

    def test_the_date_is_part_of_the_output_contract_not_just_the_preamble(self):
        s = self.system()
        self.assertIn("publication date", s)
        self.assertIn("(Reuters, Jul 29)", s)      # the shape the filter reads
        self.assertIn(TODAY, s)

    def test_the_tense_rule_names_the_shape_of_event_that_fails(self):
        s = self.system()
        self.assertIn("bounded event", s)
        self.assertIn("has finished is over", s)
        self.assertIn(_recency.TENSE_RULE, s)      # shared, not a second copy

    def test_the_good_news_line_carries_the_same_dating_rule(self):
        self.assertIn(_recency.GOOD_NEWS_DATING, self.system(good_news=True))
        self.assertNotIn(_recency.GOOD_NEWS_DATING, self.system())

    def test_the_offline_fallback_still_gets_the_tense_rule(self):
        # No web means nothing to date against, so tense is the only guard
        # that still applies to a model-knowledge brief.
        self.assertIn(_recency.TENSE_RULE, worldbrief._SYSTEM_OFFLINE)


class LiveBriefFilterTest(unittest.TestCase):
    def build(self, reply, extras=None):
        return asyncio.run(worldbrief._build_brief(
            ctx_for(reply, extras=extras)))

    def test_a_line_that_dates_itself_stale_does_not_reach_the_owner(self):
        out = self.build(
            f"🌍 World brief — LIVE, {TODAY}\n"
            f"• A summit opened in Vienna. {stamp()}\n"
            f"• The World Cup is underway at Levi's Stadium."
            f" {stamp(-11, 'Mercury News')}"
        )
        self.assertIn("summit opened", out)
        self.assertNotIn("World Cup", out)
        self.assertIn("LIVE", out)          # the header line is not an item

    def test_an_undated_line_still_survives_because_this_brief_must_not_go_dark(self):
        # Strict mode is right for the city briefs, whose body may be empty
        # because the weather ships separately. Here an all-drop would blank
        # the owner's daily brief on a formatting difference.
        out = self.build(
            f"🌍 World brief — LIVE, {TODAY}\n"
            "• Markets closed higher on the week.\n"
            f"• A summit opened in Vienna. {stamp()}"
        )
        self.assertIn("Markets closed higher", out)
        self.assertIn("summit opened", out)

    def test_an_undated_good_news_line_is_dropped_even_in_lenient_mode(self):
        # It is the one line in this brief grounded in nothing but a search.
        out = self.build(
            f"🌍 World brief — LIVE, {TODAY}\n"
            f"• A summit opened in Vienna. {stamp()}\n"
            "🌤 A malaria vaccine cleared trials."
        )
        self.assertIn("summit opened", out)
        self.assertNotIn("malaria", out)

    def test_a_dated_good_news_line_survives(self):
        out = self.build(
            f"🌍 World brief — LIVE, {TODAY}\n"
            f"• A summit opened in Vienna. {stamp()}\n"
            f"🌤 A malaria vaccine cleared trials. {stamp(-1, 'Nature')}"
        )
        self.assertIn("malaria", out)

    def test_a_brief_filtered_down_to_nothing_is_no_brief_at_all(self):
        # _build_brief returning None is the plugin's existing "say nothing"
        # signal; a header line with no items under it is not a brief.
        self.assertIsNone(self.build(f"• Old news. {stamp(-30)}"))

    def test_the_offline_fallback_is_not_filtered(self):
        # It is explicitly model knowledge and already carries its own
        # disclaimer; holding it to a dating contract it was never given
        # would delete it wholesale.
        out = asyncio.run(worldbrief._build_brief(
            ctx_for("🌍 World brief\n• Markets have been choppy.", cc=False)))
        self.assertIn("Markets have been choppy", out)
        self.assertIn("not live data", out)


# --------------------------------------------------------------------------- #
# the breaking-news watch → digest queue
# --------------------------------------------------------------------------- #

class WatchRecencyTest(unittest.TestCase):
    def parse(self, line):
        raw = ('[{"topic": "a story", "line": %s, "sev": "notable"}]'
               % ('"%s"' % line))
        return worldbrief._parse_watch(raw)

    def test_the_watch_prompt_asks_for_a_dated_line(self):
        s = worldbrief._system_watch(["https://x.test"], [], TODAY, [])
        self.assertIn("publication date in parentheses", s)
        self.assertIn("(Reuters, Jul 29)", s)
        self.assertIn(_recency.TENSE_RULE, s)

    def test_a_stale_dated_alert_never_enters_the_digest_queue(self):
        # The queue holds a line for up to 36h and flushes it undated, so a
        # line that was already old when written would land reading as new.
        self.assertEqual(
            self.parse("The World Cup is underway at Levi's Stadium. "
                       + stamp(-11, "Mercury News")), [])

    def test_a_current_dated_alert_passes(self):
        items = self.parse("A summit opened in Vienna. " + stamp())
        self.assertEqual(len(items), 1)
        self.assertIn("summit", items[0]["line"])

    def test_an_undated_alert_still_passes(self):
        items = self.parse("A summit opened in Vienna.")
        self.assertEqual(len(items), 1)

    def test_none_and_garbage_still_fail_closed(self):
        self.assertEqual(worldbrief._parse_watch("NONE"), [])
        self.assertEqual(worldbrief._parse_watch("{not json"), [])


if __name__ == "__main__":
    unittest.main()


class WatchDedupeTest(unittest.TestCase):
    """Adding a source stamp to every watch line must not weaken the dedupe
    that keeps the same story from alerting twice."""

    def test_the_stamp_is_not_part_of_the_dedupe_key(self):
        a = worldbrief._norm_topic(
            "vienna summit " + _recency.without_stamp(
                f"A summit opened in Vienna. {stamp(0, 'Reuters')}"))
        b = worldbrief._norm_topic(
            "vienna summit " + _recency.without_stamp(
                f"A summit opened in Vienna. {stamp(-1, 'AP')}"))
        self.assertEqual(a, b)

    def test_a_line_with_no_stamp_is_left_alone(self):
        line = "A summit opened in Vienna."
        self.assertEqual(_recency.without_stamp(line), line)

    def test_a_trailing_parenthetical_that_is_not_a_date_is_left_alone(self):
        line = "The bill passed the Senate (by two votes)"
        self.assertEqual(_recency.without_stamp(line), line)


# --------------------------------------------------------------------------- #
# daily spark — persona instruction folded into the SAME calls (never new)
# --------------------------------------------------------------------------- #

class DailySparkFoldTest(unittest.TestCase):
    def test_spark_folded_when_passed(self):
        s = worldbrief._system_live(
            ["https://x.test"], [], TODAY,
            spark=persona.daily_spark("2026-08-03"),
        )
        self.assertIn("💡", s)
        self.assertIn("🧭", s)
        self.assertIn("Never a famous quote", s)

    def test_no_spark_by_default(self):
        s = worldbrief._system_live(["https://x.test"], [], TODAY)
        self.assertNotIn("💡", s)

    def test_spark_and_good_news_coexist(self):
        s = worldbrief._system_live(
            ["https://x.test"], [], TODAY,
            good_news=True, spark=persona.daily_spark("2026-08-03"),
        )
        self.assertIn("💡", s)
        self.assertIn(persona.GOOD_NEWS_INSTRUCTION, s)
