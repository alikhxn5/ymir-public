"""Reading the answer back out of a device session's CLI output.

Why this exists (live failure, 2026-08-14): `claude -p --output-format json`
wrote its JSON envelope to stdout AND appended its own diagnostic line after
it — "Client.listTools() called but server does not advertise tools capability
- returning empty list". Whole-buffer `json.loads` therefore raised, and the
except branch returned `r.stdout[-800:]`: the owner asked "hello?" and got back
a truncated tail that started mid-token at `okens":15488` and carried
`costUSD`, cache token counts and a session uuid. The actual answer ("Hey — I'm
here. What do you need?") was sitting in the `result` field of that same
buffer.

Two rules, both tested here:
  - find `result` even when the envelope shares stdout with other output,
  - never hand raw CLI internals to the owner as if they were an answer.

Run:  cd ~/ymir && bash scripts/test.sh tests.test_device_output -v
"""

from __future__ import annotations

import json
import unittest

from ymir.plugins.device import _result_text

ANSWER = "Hey — I'm here. What do you need?"

#: Trimmed but structurally faithful to the envelope seen live.
ENVELOPE = json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": ANSWER,
    "duration_ms": 1917,
    "modelUsage": {
        "claude-opus-5[1m]": {
            "inputTokens": 2, "outputTokens": 16,
            "cacheReadInputTokens": 19829, "cacheCreationInputTokens": 15488,
            "costUSD": 0.16520449999999998,
        }
    },
    "uuid": "5082652a-f3e2-467b-befe-0c98dd347bcd",
})

NOISE = ("Client.listTools() called but server does not advertise tools "
         "capability - returning empty list")


class ResultExtractionTest(unittest.TestCase):
    def test_a_clean_envelope(self):
        self.assertEqual(_result_text(ENVELOPE), ANSWER)

    def test_trailing_diagnostics_do_not_hide_the_answer(self):
        # The exact live shape: object, newline, the CLI's own chatter.
        self.assertEqual(_result_text(ENVELOPE + "\n" + NOISE + "\n"), ANSWER)

    def test_leading_diagnostics_do_not_hide_the_answer(self):
        self.assertEqual(_result_text(NOISE + "\n" + ENVELOPE), ANSWER)

    def test_diagnostics_on_both_sides(self):
        self.assertEqual(
            _result_text(NOISE + "\n" + ENVELOPE + "\n" + NOISE + "\n"), ANSWER)

    def test_cli_internals_never_come_back_as_an_answer(self):
        # The old fallback returned stdout[-800:]. Whatever this returns, it
        # must not be the machinery.
        for raw in (ENVELOPE + "\n" + NOISE, NOISE, "", "not json at all"):
            got = _result_text(raw)
            for leak in ("costUSD", "cacheReadInputTokens", "modelUsage",
                         "uuid", "listTools"):
                self.assertNotIn(
                    leak, got,
                    "CLI internals (%s) surfaced as the reply for %r" % (leak, raw[:40]))

    def test_unparsable_output_yields_nothing_rather_than_garbage(self):
        self.assertEqual(_result_text("not json at all"), "")
        self.assertEqual(_result_text(""), "")

    def test_an_empty_result_field_is_not_an_answer(self):
        self.assertEqual(_result_text(json.dumps({"result": "", "uuid": "x"})), "")

    def test_the_first_envelope_with_a_result_wins(self):
        # Streaming leftovers can put several objects on stdout; the one that
        # carries `result` is the completion.
        stream = ('{"type":"message","content":[]}\n'
                  '{"type":"system","subtype":"init"}\n' + ENVELOPE)
        self.assertEqual(_result_text(stream), ANSWER)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
