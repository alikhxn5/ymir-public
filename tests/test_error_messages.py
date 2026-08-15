"""Tests for what a failure LOOKS LIKE to the person reading it.

Every unhandled plugin failure used to be texted as `TypeError: 'NoneType'
object is not subscriptable`, and every routing failure the same way. That is a
log line, not a message: it names a Python class, it can carry a path or a
fragment of the CLI's output, and it tells him nothing he can act on.

What is pinned here:

  * the log keeps everything. `_log.exception` still runs with the live
    exception, so the traceback is not traded away for the nicer wording;
  * the reply names no Python type, no traceback and no exception text;
  * a model failure gets the sentence for ITS category. brain already sorts
    failures into auth / quota / capacity / network / configuration / unknown
    (plus timeout, unavailable, protocol and backoff), and a quota problem must
    not read like a network problem, because they need opposite reactions;
  * the category actually rides the exception from the raise site, proved
    against a faked `claude -p` process rather than a hand-built error;
  * ConfigError and CapExceeded still pass through verbatim, since those two
    were already written for him and say which knob to turn.

Fully offline: no subprocess, no network, no model.

Run:  cd ~/ymir && bash scripts/test.sh -q -k test_error_messages
"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import dataclass, field
from unittest import mock
from unittest.mock import AsyncMock, patch

from ymir import provider_health, router as router_mod
from ymir.brain import (
    FAILURE_SENTENCES,
    Brain,
    BrainError,
    BrainTimeout,
    BrainUnavailable,
    _cli_failure_detail,
    failure_sentence,
)
from ymir.config import Config, ConfigError
from ymir.events import Message, Reply
from ymir.plugins.base import Context, Plugin
from ymir.router import Dispatcher
from ymir.usage import CapExceeded

# One representative line of CLI output per category the classifier assigns.
# Kept next to the mapping test so a new category cannot be added to the
# classifier without a sentence to go with it.
CLI_OUTPUT = {
    "auth": "Please log in again, your session expired",
    "quota": "Usage limit reached until 2 PM",
    "capacity": "Service temporarily unavailable, overloaded",
    "network": "getaddrinfo failed: dns lookup error",
    "configuration": "invalid settings in mcp config",
    "unknown": "something went sideways",
}


# --------------------------------------------------------------------------- #
# category -> sentence
# --------------------------------------------------------------------------- #

class CategorySentenceTest(unittest.TestCase):
    def test_every_category_the_classifier_assigns_has_a_sentence(self):
        for category, line in CLI_OUTPUT.items():
            with self.subTest(category=category):
                assigned, _detail = _cli_failure_detail(b"", line.encode(), 1)
                self.assertEqual(assigned, category)
                self.assertIn(assigned, FAILURE_SENTENCES)

    def test_the_sentences_are_all_different(self):
        # The point of the mapping: a quota problem must not read like a
        # network problem. Identical text for two categories would be a
        # generic message wearing a table.
        sentences = list(FAILURE_SENTENCES.values())
        self.assertEqual(len(sentences), len(set(sentences)))

    def test_each_sentence_says_what_that_failure_means(self):
        # Not exhaustive wording, just the load-bearing word per category.
        for category, word in (("auth", "sign in"), ("quota", "limit"),
                               ("capacity", "overloaded"),
                               ("network", "network"),
                               ("configuration", "config"),
                               ("timeout", "deadline"),
                               ("unavailable", "PATH"),
                               ("protocol", "couldn't read"),
                               ("backoff", "paused")):
            with self.subTest(category=category):
                self.assertIn(word.lower(), FAILURE_SENTENCES[category].lower())

    def test_no_sentence_leaks_machinery(self):
        for category, sentence in FAILURE_SENTENCES.items():
            with self.subTest(category=category):
                for token in ("Traceback", "category=", "exit=", "Error:",
                              "__", "None"):
                    self.assertNotIn(token, sentence)

    def test_failure_sentence_reads_the_category_off_the_exception(self):
        self.assertEqual(failure_sentence(BrainError("x", category="quota")),
                         FAILURE_SENTENCES["quota"])
        self.assertEqual(failure_sentence(BrainError("x", category="network")),
                         FAILURE_SENTENCES["network"])

    def test_a_class_carries_its_own_category(self):
        self.assertEqual(failure_sentence(BrainTimeout("late")),
                         FAILURE_SENTENCES["timeout"])
        self.assertEqual(failure_sentence(BrainUnavailable("no cli")),
                         FAILURE_SENTENCES["unavailable"])

    def test_anything_unclassified_gets_the_unknown_sentence(self):
        self.assertEqual(failure_sentence(BrainError("plain")),
                         FAILURE_SENTENCES["unknown"])
        self.assertEqual(failure_sentence(RuntimeError("not even a brain error")),
                         FAILURE_SENTENCES["unknown"])
        self.assertEqual(failure_sentence(BrainError("x", category="martian")),
                         FAILURE_SENTENCES["unknown"])

    def test_a_raise_site_may_speak_for_itself(self):
        # An error already written for him is not flattened into the vaguer
        # category sentence.
        own = "Add API credits and set models.backend to api."
        self.assertEqual(
            failure_sentence(BrainError("diagnostic", category="configuration",
                                        sentence=own)),
            own,
        )


class CategoryIsWiredTest(unittest.TestCase):
    """The category has to arrive on the exception from the real raise site,
    not just be settable by hand."""

    def setUp(self):
        provider_health.reset_for_tests()
        self.addCleanup(provider_health.reset_for_tests)

    def _cc_failure(self, stdout: bytes, returncode: int = 1):
        class Proc:
            pass

        proc = Proc()
        proc.returncode = returncode

        async def communicate():
            return stdout, b""

        proc.communicate = communicate
        proc.kill = lambda: None
        spawn = AsyncMock(return_value=proc)
        brain = Brain(Config())
        with patch("ymir.brain.asyncio.create_subprocess_exec", spawn):
            with self.assertRaises(BrainError) as caught:
                asyncio.run(brain._cc("hello", allowed_tools=[]))
        return caught.exception

    def test_a_quota_failure_arrives_tagged_quota(self):
        err = self._cc_failure(b'{"is_error":true,"result":"Usage limit reached"}')
        self.assertEqual(err.category, "quota")
        self.assertEqual(failure_sentence(err), FAILURE_SENTENCES["quota"])
        # The diagnostic is still in the exception text, for the log.
        self.assertIn("category=quota", str(err))

    def test_an_auth_failure_arrives_tagged_auth(self):
        err = self._cc_failure(b'{"is_error":true,"result":"Please log in again"}')
        self.assertEqual(err.category, "auth")
        self.assertNotEqual(failure_sentence(err), FAILURE_SENTENCES["quota"])

    def test_unreadable_output_is_a_protocol_failure(self):
        err = self._cc_failure(b"not json at all", returncode=0)
        self.assertEqual(err.category, "protocol")
        self.assertEqual(failure_sentence(err), FAILURE_SENTENCES["protocol"])


# --------------------------------------------------------------------------- #
# what the dispatcher actually sends
# --------------------------------------------------------------------------- #

class FakeBrain:
    cc = True
    usage = None

    def __init__(self, boom=None):
        self.boom = boom

    async def route(self, text, attachments, catalog, history=None):
        if self.boom is not None:
            raise self.boom
        return {"intent": "probe", "params": {}}


class FakeTasks:
    def __init__(self):
        self.spawned = []

    def spawn(self, name, chat_id, coro, timeout=None):
        self.spawned.append(coro)
        return "t1"

    async def run_sync(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)


class FakeMemory:
    def __init__(self):
        self.rows = []

    def add(self, chat_id, role, content, source=""):
        self.rows.append((role, content))

    def history(self, chat_id, limit=20):
        return []


@dataclass
class FakeConfig:
    voice: object = None
    extras: dict = field(default_factory=dict)


class BoomPlugin(Plugin):
    name = "probe"
    intents = ("probe",)
    description = "raises whatever it was built with"

    def __init__(self, exc):
        self.exc = exc

    async def handle(self, msg, params, ctx):
        raise self.exc


SECRET_ISH = "'NoneType' object has no attribute 'token' at /Users/you/ymir/x.py"


class _SendBase(unittest.TestCase):
    def dispatch(self, plugin, brain=None):
        async def notify(chat_id, reply):
            return None

        ctx = Context(config=FakeConfig(), brain=brain or FakeBrain(),
                      memory=FakeMemory(), tasks=FakeTasks(), notify=notify,
                      extras={"skills": {"enabled": False}})
        d = Dispatcher(ctx, [plugin])
        sent: list[Reply] = []

        async def send(reply):
            sent.append(reply)

        async def go():
            await d.handle(Message(chat_id="c", text="go", source="imessage"),
                           send)
            for coro in ctx.tasks.spawned:
                await coro

        asyncio.run(go())
        return sent


class PluginFailureTextTest(_SendBase):
    def test_the_reply_names_no_python_type_and_no_exception_text(self):
        sent = self.dispatch(BoomPlugin(AttributeError(SECRET_ISH)))
        self.assertEqual(len(sent), 1)
        text = sent[0].text
        self.assertNotIn("AttributeError", text)
        self.assertNotIn("NoneType", text)
        self.assertNotIn("/Users/you", text)
        self.assertNotIn("Traceback", text)

    def test_the_reply_says_what_failed_and_what_to_do(self):
        sent = self.dispatch(BoomPlugin(RuntimeError("boom")))
        text = sent[0].text
        self.assertIn("probe failed", text)
        self.assertIn("Try again", text)
        self.assertIn("selfcheck", text)

    def test_the_log_still_gets_the_whole_exception(self):
        # The nicer wording must not cost the diagnostic channel.
        with mock.patch.object(router_mod, "_log") as log:
            self.dispatch(BoomPlugin(AttributeError(SECRET_ISH)))
        log.exception.assert_called()

    def test_a_model_failure_inside_a_plugin_gets_its_category_sentence(self):
        sent = self.dispatch(BoomPlugin(BrainError("claude-code failed:"
                                                   " category=quota exit=1"
                                                   " detail=usage limit",
                                                   category="quota")))
        text = sent[0].text
        self.assertIn(FAILURE_SENTENCES["quota"], text)
        self.assertNotIn("category=quota", text)
        self.assertNotIn("exit=1", text)


class RoutingFailureTextTest(_SendBase):
    def test_a_brain_error_becomes_its_category_sentence(self):
        sent = self.dispatch(
            BoomPlugin(RuntimeError("unreached")),
            brain=FakeBrain(BrainError("claude-code failed: category=auth"
                                       " exit=1 detail=please log in",
                                       category="auth")),
        )
        self.assertEqual(len(sent), 1)
        self.assertIn(FAILURE_SENTENCES["auth"], sent[0].text)
        self.assertNotIn("category=auth", sent[0].text)
        self.assertNotIn("exit=1", sent[0].text)

    def test_two_different_categories_read_differently(self):
        auth = self.dispatch(BoomPlugin(RuntimeError("x")),
                             brain=FakeBrain(BrainError("d", category="auth")))
        quota = self.dispatch(BoomPlugin(RuntimeError("x")),
                              brain=FakeBrain(BrainError("d", category="quota")))
        self.assertNotEqual(auth[0].text, quota[0].text)

    def test_an_unexpected_routing_error_names_no_python_type(self):
        sent = self.dispatch(BoomPlugin(RuntimeError("x")),
                             brain=FakeBrain(KeyError(SECRET_ISH)))
        text = sent[0].text
        self.assertNotIn("KeyError", text)
        self.assertNotIn("NoneType", text)
        self.assertNotIn("/Users/you", text)
        self.assertIn("log", text)

    def test_an_unexpected_routing_error_is_still_logged_in_full(self):
        with mock.patch.object(router_mod, "_log") as log:
            self.dispatch(BoomPlugin(RuntimeError("x")),
                          brain=FakeBrain(KeyError(SECRET_ISH)))
        log.exception.assert_called()

    def test_a_config_error_still_says_which_key(self):
        sent = self.dispatch(
            BoomPlugin(RuntimeError("x")),
            brain=FakeBrain(ConfigError("config.imessage: unknown keys ['db']")),
        )
        self.assertIn("config.imessage: unknown keys", sent[0].text)

    def test_the_daily_cap_still_says_the_numbers(self):
        sent = self.dispatch(
            BoomPlugin(RuntimeError("x")),
            brain=FakeBrain(CapExceeded("Daily token cap reached (10/10).")),
        )
        self.assertIn("Daily token cap reached (10/10).", sent[0].text)


# --------------------------------------------------------------------------- #
# the same rule, across every plugin
# --------------------------------------------------------------------------- #

class NoClassNamesInRepliesTest(unittest.TestCase):
    """No reply anywhere may interpolate a Python exception CLASS NAME.

    Five plugins did: appfactory, device, facts and skillctl twice. A class
    name is the worst of both worlds, since it means nothing to the person
    reading it and it is not even the part a developer needs (that is the
    traceback, which is in the log either way).

    This walks the AST rather than grepping, so a reply split across lines or
    built with implicit concatenation cannot slip past. Interpolating `{e}`
    itself is NOT flagged here: plenty of sites quote a service's own message
    ("Couldn't reach Canvas: 401 unauthorized"), which is genuinely useful, and
    those are a judgement call per site rather than a rule.
    """

    @staticmethod
    def _offenders(path):
        import ast

        tree = ast.parse(path.read_text())
        bad = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
            if name != "Reply":
                continue
            for kw in node.keywords:
                if kw.arg != "text":
                    continue
                for inner in ast.walk(kw.value):
                    if isinstance(inner, ast.Attribute) and inner.attr == "__name__":
                        bad.append(node.lineno)
        return bad

    def test_no_plugin_texts_an_exception_class_name(self):
        import pathlib

        from ymir.plugins import base

        # ymir.plugins is a namespace package with no __init__, so the
        # directory comes from a module inside it.
        root = pathlib.Path(base.__file__).parent
        offenders = {}
        for path in sorted(root.glob("*.py")):
            hits = self._offenders(path)
            if hits:
                offenders[path.name] = hits
        self.assertEqual(offenders, {})

    def test_the_dispatcher_does_not_either(self):
        import pathlib

        self.assertEqual(
            self._offenders(pathlib.Path(router_mod.__file__)), [])


if __name__ == "__main__":
    unittest.main()
