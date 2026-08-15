"""wsbbuzz._http_get — the bounded transient retry.

Regression cover for 2026-08-04: the nightly round died on a single Arctic
Shift 422 that, replayed minutes later from the same host with identical
parameters, returned 222 posts. The job runs every 24h, so that one blip
cost a whole day's digest.

Every test here fails against the pre-fix _http_get, which made exactly one
attempt and let any error escape.
"""

import unittest
import urllib.error
from unittest import mock

from ymir.plugins import wsbbuzz


class _Resp:
    """Minimal stand-in for the urlopen context manager."""

    def __init__(self, body=b"ok", status=200):
        self._body, self.status = body, status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code):
    return urllib.error.HTTPError("http://x", code, "boom", {}, None)


class TransientRetryTest(unittest.TestCase):
    def test_the_observed_422_is_retried_and_succeeds(self):
        """The exact 2026-08-04 failure: 422 once, then a good response."""
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise _http_error(422)
            return _Resp(b"posts")

        with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
            got = wsbbuzz._http_get("http://x", sleep=lambda s: None)

        self.assertEqual(got, b"posts")
        self.assertEqual(len(calls), 2, "should have retried exactly once")

    def test_every_transient_status_is_retried(self):
        for code in sorted(wsbbuzz.TRANSIENT_STATUSES):
            with self.subTest(code=code):
                calls = []

                def fake(req, timeout=None, _c=code):
                    calls.append(1)
                    if len(calls) == 1:
                        raise _http_error(_c)
                    return _Resp(b"ok")

                with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
                    self.assertEqual(
                        wsbbuzz._http_get("http://x", sleep=lambda s: None), b"ok"
                    )
                self.assertEqual(len(calls), 2)

    def test_connection_errors_are_retried(self):
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.URLError("connection reset")
            return _Resp(b"late")

        with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
            self.assertEqual(
                wsbbuzz._http_get("http://x", sleep=lambda s: None), b"late"
            )
        self.assertEqual(len(calls), 3)


class NonTransientTest(unittest.TestCase):
    def test_client_errors_raise_on_the_first_attempt(self):
        """A malformed request must fail loudly, not be retried into a timeout."""
        for code in (400, 401, 403, 404):
            with self.subTest(code=code):
                calls = []

                def fake(req, timeout=None, _c=code):
                    calls.append(1)
                    raise _http_error(_c)

                with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
                    with self.assertRaises(urllib.error.HTTPError):
                        wsbbuzz._http_get("http://x", sleep=lambda s: None)
                self.assertEqual(len(calls), 1, "non-transient must not retry")


class ExhaustionTest(unittest.TestCase):
    def test_persistent_transient_failure_still_raises(self):
        """A real outage must still abandon the round — retry is bounded."""
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            raise _http_error(503)

        with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
            with self.assertRaises(urllib.error.HTTPError):
                wsbbuzz._http_get("http://x", sleep=lambda s: None)

        self.assertEqual(len(calls), wsbbuzz.HTTP_ATTEMPTS)

    def test_backoff_grows_between_attempts(self):
        slept = []

        def fake(req, timeout=None):
            raise _http_error(429)

        with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake):
            with self.assertRaises(urllib.error.HTTPError):
                wsbbuzz._http_get("http://x", sleep=slept.append)

        # One sleep fewer than attempts: no wait after the final failure.
        self.assertEqual(len(slept), wsbbuzz.HTTP_ATTEMPTS - 1)
        self.assertEqual(slept, sorted(slept))
        self.assertTrue(all(s > 0 for s in slept))

    def test_no_sleep_on_success(self):
        slept = []
        with mock.patch.object(
            wsbbuzz.urllib.request, "urlopen", lambda req, timeout=None: _Resp()
        ):
            wsbbuzz._http_get("http://x", sleep=slept.append)
        self.assertEqual(slept, [])


class FetchIntegrationTest(unittest.TestCase):
    def test_a_blip_mid_pagination_no_longer_kills_the_pull(self):
        """The round survives a 422 on the second page."""
        import json

        def page(ids, ts0):
            return json.dumps(
                {
                    "data": [
                        {
                            "id": i,
                            "created_utc": ts0 + n,
                            "title": "t",
                            "selftext": "",
                            "score": 1,
                            "num_comments": 0,
                        }
                        for n, i in enumerate(ids)
                    ]
                }
            ).encode()

        full = [str(n) for n in range(wsbbuzz.PAGE_LIMIT)]
        responses = [
            _Resp(page(full, 1_700_000_000)),      # page 1: full -> keep going
            _http_error(422),                       # the blip
            _Resp(page(["z"], 1_700_000_500)),     # page 2 retried: short -> stop
        ]

        def fake(req, timeout=None):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with mock.patch.object(wsbbuzz.urllib.request, "urlopen", fake), \
             mock.patch.object(wsbbuzz.time, "sleep", lambda s: None):
            import tempfile
            from pathlib import Path

            with tempfile.TemporaryDirectory() as d:
                posts = wsbbuzz.fetch_day_posts("2026-08-03", cache_dir=Path(d))

        self.assertEqual(len(posts), wsbbuzz.PAGE_LIMIT + 1)
        self.assertEqual(responses, [], "all three responses consumed")


if __name__ == "__main__":
    unittest.main()
