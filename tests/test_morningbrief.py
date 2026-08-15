"""Recency tests for morningbrief — the one carve-out in an otherwise grounded
brief.

This brief cannot produce the failure kinbrief shipped on 2026-07-30: it
has no place section, and its system prompt already says "Do not invent
anything not in the notes", with the notes gathered locally from the calendar,
Canvas, SoundCloud and the weather API.

The exception is the optional persona good-news line, which is explicitly
allowed to come from a bare WebSearch with nothing else grounding it. That is
the same shape the World Cup line had: a single sentence, no source, no date,
present tense. So it now carries the dating rule, and because it is prefixed
with a fixed marker it is the one line a deterministic filter can find without
guessing at the shape of everything around it.

Offline: no network, no `claude -p`, no AppleScript. `_gather` is replaced, the
brain is a fake, and iCloud filing is switched off in extras.

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_morningbrief -v
"""

from __future__ import annotations

import asyncio
import time
import unittest

from ymir.plugins import _recency, morningbrief
from ymir.plugins.base import Context

#: iCloud auto-filing defaults ON when unconfigured, and it writes a file.
_NO_FILING = {"icloud_filer": {"enabled": False}}
_GOOD_NEWS_ON = {"persona": {"enabled": True, "style": "renaissance",
                             "good_news": True}}


def stamp(offset_days: int = 0, source: str = "Nature") -> str:
    when = time.localtime(time.time() + offset_days * 86400)
    return f"({source}, {time.strftime('%b %d', when)})"


class FakeTasks:
    async def run_sync(self, fn, *a, **kw):
        return fn(*a, **kw)


class FakeBrain:
    def __init__(self, reply=""):
        self.reply, self.calls = reply, []

    async def chat(self, prompt, system=None, max_tokens=None, **kw):
        self.calls.append({"prompt": prompt, "system": system})
        return self.reply


def ctx_for(reply, extras=None):
    merged = dict(_NO_FILING)
    merged.update(extras or {})
    return Context(config=None, brain=FakeBrain(reply), memory=None,
                   tasks=FakeTasks(), notify=None, extras=merged)


class _Base(unittest.TestCase):
    """Replace the gather step: nothing in these tests may touch the calendar,
    Canvas, SoundCloud or the weather API."""

    def setUp(self):
        self._orig_gather = morningbrief._gather

        async def _fake_gather(ctx, include):
            return {"weather": "Nashville: clear, 78F."}
        morningbrief._gather = _fake_gather
        self.addCleanup(setattr, morningbrief, "_gather", self._orig_gather)

    def build(self, reply, extras=None):
        return asyncio.run(morningbrief._build_brief(ctx_for(reply, extras)))


class GoodNewsDatingTest(_Base):
    def test_the_addon_requires_a_source_and_a_date(self):
        s = morningbrief._system_for(_GOOD_NEWS_ON)
        self.assertIn(_recency.GOOD_NEWS_DATING, s)
        self.assertIn("(Nature, Jul 29)", s)
        self.assertIn("If you cannot date it, skip the line.", s)

    def test_the_addon_carries_the_tense_rule_too(self):
        s = morningbrief._system_for(_GOOD_NEWS_ON)
        self.assertIn(_recency.TENSE_RULE, s)
        self.assertIn("bounded event", s)

    def test_the_rule_rides_the_existing_fuse_call_and_adds_no_second_one(self):
        ctx = ctx_for("Good morning.", _GOOD_NEWS_ON)
        asyncio.run(morningbrief._build_brief(ctx))
        self.assertEqual(len(ctx.brain.calls), 1)

    def test_nothing_changes_when_the_good_news_line_is_off(self):
        # test_persona pins _system_for(off) == _SYSTEM; keep it that way.
        self.assertEqual(morningbrief._system_for({}), morningbrief._SYSTEM)


class GoodNewsFilterTest(_Base):
    def test_an_undated_good_news_line_never_reaches_the_owner(self):
        out = self.build(
            "Good morning. Clear and 78 today, one class at 11.\n"
            "🌤 A malaria vaccine is being rolled out across Africa.\n"
            "Bottom line: an easy day.",
            _GOOD_NEWS_ON)
        self.assertNotIn("malaria", out)
        self.assertIn("Clear and 78", out)       # the grounded brief is intact
        self.assertIn("Bottom line", out)

    def test_a_stale_dated_good_news_line_goes_too(self):
        out = self.build(
            "Good morning. Clear and 78 today.\n"
            f"🌤 A malaria vaccine cleared trials. {stamp(-40)}\n"
            "Bottom line: an easy day.",
            _GOOD_NEWS_ON)
        self.assertNotIn("malaria", out)

    def test_a_current_dated_good_news_line_survives(self):
        out = self.build(
            "Good morning. Clear and 78 today.\n"
            f"🌤 A malaria vaccine cleared trials. {stamp(-1)}\n"
            "Bottom line: an easy day.",
            _GOOD_NEWS_ON)
        self.assertIn("malaria", out)

    def test_the_filter_touches_only_the_marked_line(self):
        raw = ("Good morning. Clear and 78 today, one class at 11.\n"
               "Due: the stats problem set, Friday.\n"
               "Bottom line: an easy day.")
        self.assertEqual(self.build(raw, _GOOD_NEWS_ON), raw)

    def test_a_brief_that_is_only_an_undated_line_still_says_something(self):
        # The fused message must never come back empty; the plugin's own
        # fallback greeting stands in.
        out = self.build("🌤 A vaccine was approved.", _GOOD_NEWS_ON)
        self.assertTrue(out.strip())
        self.assertNotIn("vaccine", out)


if __name__ == "__main__":
    unittest.main()
