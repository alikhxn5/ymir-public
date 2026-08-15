"""/gapi/status: public counters, nothing else.

unittest, not pytest, to match the repo runner (`python -m unittest
tests.test_guest_status`) and the rest of tests/test_guest*.py. No pytest
fixtures (tmp_path) and no pytest as a dependency anywhere in this file.
"""
import shutil
import tempfile
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from ymir.config import Config
from ymir.transports.guestweb import GuestWebTransport

# Loopback, exactly like the other guest tests: the guard middleware in
# guestweb.py rejects any non-loopback client with a 403 before a route ever
# runs, so a non-loopback TestClient would test the guard, not the endpoint.
OK_CLIENT = ("127.0.0.1", 50000)

_SNAPSHOT = {"ok": True, "version": "2.0.0", "uptime_s": 123, "plugins": 61,
             "ts": 1}


def _snapshot_fn(value):
    """Shape a value into what the `status_snapshot` constructor kwarg wants.

    None means no capability injected at all (construction without the
    kwarg, since the constructor default is also None). A dict is wrapped in
    the zero-arg callable main.py actually injects. A callable (for example
    one that raises) is passed straight through, unwrapped.
    """
    if value is None or callable(value):
        return value
    return lambda: value


class GuestStatusTest(unittest.TestCase):
    """Mirrors the fixture pattern in tests/test_guestweb.py's GuestWebCase:
    a temp dir for config/data, GuestWebTransport built directly, TestClient
    pinned to a loopback peer."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="guest-status-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _transport(self, snapshot=_SNAPSHOT):
        block = {"enabled": True, "host": "127.0.0.1", "port": 8788,
                 "daily_message_cap": 3, "global_daily_cap": 5, "people": []}
        return GuestWebTransport(
            Config(extras={"guests": block}), None, None,
            config_path=self.tmp / "config.json", data_dir=self.tmp / "data",
            status_snapshot=_snapshot_fn(snapshot))

    def _client(self, snapshot=_SNAPSHOT):
        wt = self._transport(snapshot)
        return wt, TestClient(wt.app, base_url="https://testserver",
                              client=OK_CLIENT)

    def test_status_returns_counters_and_cors(self):
        _, c = self._client()
        r = c.get("/gapi/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["access-control-allow-origin"],
                         "https://ilovemcars.com")
        body = r.json()
        self.assertEqual(body, {"ok": True, "version": "2.0.0",
                                "uptime_s": 123, "plugins": 61, "ts": 1})

    def test_status_counters_only_no_leakage(self):
        _, c = self._client()
        body = c.get("/gapi/status").json()
        self.assertTrue(set(body) <= {"ok", "version", "uptime_s", "plugins",
                                      "ts"})
        self.assertTrue(all(isinstance(v, (bool, int, str))
                            for v in body.values()))

    def test_status_without_snapshot_says_not_ok(self):
        _, c = self._client(snapshot=None)  # construction without the kwarg
        body = c.get("/gapi/status").json()
        self.assertEqual(body, {"ok": False})

    def test_status_filters_a_leaking_snapshot_to_the_allowlist(self):
        # The allowlist must be a real filter, not `dict(snap)`: a snapshot
        # function that (by bug or future edit) hands back an extra field
        # must never let it reach a guest's browser.
        leaking = dict(_SNAPSHOT, secret="owner-internal-value")
        _, c = self._client(snapshot=leaking)
        r = c.get("/gapi/status")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"ok", "version", "uptime_s", "plugins",
                                     "ts"})
        self.assertNotIn("secret", body)
        self.assertNotIn("owner-internal-value", r.text)

    def test_status_snapshot_error_is_dark_state_with_cors(self):
        def boom():
            raise RuntimeError("internal detail must not leak")

        _, c = self._client(snapshot=boom)
        r = c.get("/gapi/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["access-control-allow-origin"],
                         "https://ilovemcars.com")
        self.assertEqual(r.json(), {"ok": False})
        self.assertNotIn("internal detail", r.text)

    def test_status_rate_limited_is_dark_state_with_cors_not_429(self):
        # Force just the route's own per-client bucket to deny, leaving the
        # shared /gapi/ guard bucket (a separate key, checked earlier in the
        # middleware) untouched, so this exercises the status route's own
        # throttle branch specifically rather than depending on how many
        # requests it takes to drain either bucket for real.
        wt = self._transport()
        real_allow = wt._allow

        def throttled(key, capacity, rate):
            if key.startswith("status:"):
                return False
            return real_allow(key, capacity, rate)

        wt._allow = throttled
        c = TestClient(wt.app, base_url="https://testserver", client=OK_CLIENT)
        r = c.get("/gapi/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["access-control-allow-origin"],
                         "https://ilovemcars.com")
        self.assertEqual(r.json(), {"ok": False})


if __name__ == "__main__":
    unittest.main()
