"""Owner SSO tests for the web transport: a VERIFIED Cloudflare Access
identity (RS256 signature against the team keys, pinned audience, issuer,
expiry, owner email, and the Host pinned to the Access hostname) fully
authenticates /api/* and /ws with no app token. Every other request shape
keeps the app token requirement, the failure counters, and the throttle.
All offline (TestClient, no daemon, no network: the JWKS client is preset,
so verification runs the real PyJWT decode against a local test key).

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_web_sso -v
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ymir.config import Config, WebCfg
from ymir.events import Reply
from ymir.transports.web import WebTransport

TOKEN = "test-token-123"
TAILNET_CLIENT = ("127.0.0.1", 50000)
PUBLIC_CLIENT = ("2601:14f:8005:cca0::1234", 40000)
ACCESS_HOST = "ymir.example.com"
TEAM = "team.cloudflareaccess.com"
AUD = "aud-tag-0123456789abcdef"
EMAIL = "owner@example.com"


class FakeTasks:
    def list(self):
        return []

    def running(self):
        return 0

    def cancel(self, task_id):
        return False


class FakeMemory:
    def stats(self):
        return {"total_messages": 0, "last_24h": 0}

    def history(self, chat_id, limit=50):
        return []


class FakeBrain:
    usage = None


class EchoDispatcher:
    """Replies 'ok:<text>' to each dispatched message and records it."""

    catalog = []

    def __init__(self):
        self.handled = []

    async def handle(self, msg, send):
        self.handled.append(msg)
        await send(Reply(text="ok:" + msg.text))


class FakeCtx:
    def __init__(self):
        self.brain = FakeBrain()
        self.tasks = FakeTasks()
        self.memory = FakeMemory()
        self.kernel = None
        self.extras = {}
        self.approvals = None

    async def notify(self, chat_id, reply):  # pragma: no cover
        pass


class SsoCase(unittest.TestCase):
    """Shared plumbing: an Access-configured transport with a preset JWKS
    client, so tests mint RS256 tokens locally and verify them offline."""

    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import rsa
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def _mint(self, email=EMAIL, exp_delta=300):
        import jwt as pyjwt
        now = int(time.time())
        return pyjwt.encode(
            {"email": email, "aud": AUD, "iss": f"https://{TEAM}",
             "iat": now, "exp": now + exp_delta},
            self.key, algorithm="RS256",
        )

    def _wt(self, client=PUBLIC_CLIENT, **web_kw):
        kw = dict(
            token=TOKEN,
            access_hostname=ACCESS_HOST,
            access_team_domain=TEAM,
            access_aud=AUD,
            access_email=EMAIL,
        )
        kw.update(web_kw)
        cfg = Config(web=WebCfg(**kw))
        dispatcher = EchoDispatcher()
        wt = WebTransport(cfg, dispatcher, FakeCtx())
        wt._jwks_client = SimpleNamespace(
            get_signing_key_from_jwt=lambda tok: SimpleNamespace(
                key=self.key.public_key()
            )
        )
        return wt, dispatcher, TestClient(wt.app, client=client)

    def _headers(self, email=EMAIL, host=ACCESS_HOST):
        return {"Host": host,
                "Cf-Access-Jwt-Assertion": self._mint(email=email)}


class ApiSsoTest(SsoCase):
    def test_verified_access_identity_authorizes_api(self):
        # Case 1: verified identity plus the Access Host serves /api with no
        # app token, and counts no auth failure. Sec-Fetch-Site carries the
        # same-origin proof a real browser fetch sends (CSRF gate).
        wt, _, c = self._wt()
        r = c.get("/api/status", headers={
            **self._headers(), "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("version", r.json())
        self.assertEqual(wt._auth_fail_total, 0)

    def test_email_mismatch_rejected_as_before(self):
        # Case 2: a valid signature with the wrong email stays outside.
        # Verification fails, so the CIDR gate refuses the public client
        # exactly as it did before this change.
        _, _, c = self._wt()
        r = c.get("/api/status",
                  headers=self._headers(email="intruder@example.com"))
        self.assertEqual(r.status_code, 403)

    def test_tailnet_host_still_requires_token(self):
        # Case 3: the same valid claims over a tailnet hostname stay token
        # gated. _via_access pins the Host to the Access hostname, so the
        # identity does nothing for local traffic, and the healthcheck's
        # reason=no-token contract holds.
        wt, _, c = self._wt(client=TAILNET_CLIENT)
        headers = self._headers(host="localhost:8787")
        with mock.patch.object(wt, "_note_auth_failure",
                               wraps=wt._note_auth_failure) as spy:
            r = c.get("/api/status", headers=headers)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(spy.call_args[0][2], "no-token")
        self.assertEqual(wt._auth_fail_total, 1)
        r2 = c.get("/api/status",
                   headers={**headers, "Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r2.status_code, 200)

    def test_failed_access_attempt_counts_as_bad_access_jwt(self):
        # A presented Access JWT that fails verification counts through
        # _note_auth_failure with its own reason, so the per-IP throttle
        # covers forged assertions too. Reachable shape: an allowed client
        # IP with the Access hostname listed in allowed_hosts.
        wt, _, c = self._wt(client=TAILNET_CLIENT,
                            allowed_hosts=(ACCESS_HOST,))
        headers = {"Host": ACCESS_HOST,
                   "Cf-Access-Jwt-Assertion": "eyJ.fabricated.header"}
        with mock.patch.object(wt, "_note_auth_failure",
                               wraps=wt._note_auth_failure) as spy:
            r = c.get("/api/status", headers=headers)
        self.assertEqual(r.status_code, 401)
        self.assertEqual(spy.call_args[0][2], "bad-access-jwt")
        self.assertEqual(wt._auth_fail_total, 1)


class ApiCsrfTest(SsoCase):
    """The Access identity header rides the browser's ambient cookie, so a
    hostile page could drive blind cross-site /api calls with the owner's
    identity. A tokenless Access request must prove same-origin:
    Sec-Fetch-Site same-origin, or an Origin/Referer naming the Access
    hostname. Token-authenticated requests keep their current behavior."""

    def test_cross_site_fetch_is_rejected(self):
        _, _, c = self._wt()
        r = c.get("/api/status", headers={
            **self._headers(), "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)

    def test_foreign_origin_is_rejected(self):
        _, _, c = self._wt()
        r = c.get("/api/status", headers={
            **self._headers(), "Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_no_origin_evidence_is_rejected(self):
        # a curl-style Access request with no browser headers at all has no
        # same-origin proof: fail closed. Scripted callers keep the token.
        _, _, c = self._wt()
        r = c.get("/api/status", headers=self._headers())
        self.assertEqual(r.status_code, 403)

    def test_same_origin_fetch_is_allowed(self):
        _, _, c = self._wt()
        r = c.get("/api/status", headers={
            **self._headers(), "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(r.status_code, 200)

    def test_matching_referer_is_allowed(self):
        # older browsers without Sec-Fetch-Site still send a Referer
        _, _, c = self._wt()
        r = c.get("/api/status", headers={
            **self._headers(), "Referer": f"https://{ACCESS_HOST}/"})
        self.assertEqual(r.status_code, 200)

    def test_token_requests_skip_the_origin_check(self):
        # the Authorization header already forces a CORS preflight for any
        # cross-site caller, so token auth needs no extra proof: unchanged.
        _, _, c = self._wt(client=TAILNET_CLIENT)
        r = c.get("/api/status", headers={
            "Authorization": f"Bearer {TOKEN}",
            "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 200)


class LazyVerifyTest(SsoCase):
    def test_tailnet_traffic_never_invokes_via_access(self):
        # Laziness proof: requests whose Host differs from the Access
        # hostname must never call _via_access, so tailnet and loopback
        # traffic pays nothing for JWKS or RS256 work.
        wt, _, c = self._wt(client=TAILNET_CLIENT)
        with mock.patch.object(wt, "_via_access",
                               wraps=wt._via_access) as spy:
            r1 = c.get("/api/status",
                       headers={"Authorization": f"Bearer {TOKEN}"})
            r2 = c.get("/api/status")
            with self.assertRaises(WebSocketDisconnect):
                with c.websocket_connect("/ws?session=s1"):
                    pass
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 401)
        self.assertEqual(spy.call_count, 0)


class WsSsoTest(SsoCase):
    def test_verified_access_identity_accepts_ws_without_token(self):
        # Case 4a: the socket opens on the verified identity alone and
        # dispatches normally.
        wt, dispatcher, c = self._wt()
        headers = {**self._headers(), "Origin": f"https://{ACCESS_HOST}"}
        with c.websocket_connect("/ws?session=s1", headers=headers) as ws:
            ws.send_text("hello")
            frame = ws.receive_json()
        self.assertEqual(frame["type"], "reply")
        self.assertEqual(frame["text"], "ok:hello")
        self.assertEqual(len(dispatcher.handled), 1)
        self.assertEqual(wt._auth_fail_total, 0)

    def test_ws_without_access_and_without_token_closes_4401(self):
        # Case 4b: no identity and no token still closes 4401 and counts
        # the failure.
        wt, _, c = self._wt(client=TAILNET_CLIENT)
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect("/ws?session=s1"):
                pass
        self.assertEqual(cm.exception.code, 4401)
        self.assertEqual(wt._auth_fail_total, 1)

    def test_access_ws_still_requires_session(self):
        # SSO changes the token gate only: a verified socket with no session
        # still closes 4401, and a missing session is no auth failure.
        wt, _, c = self._wt()
        headers = {**self._headers(), "Origin": f"https://{ACCESS_HOST}"}
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect("/ws", headers=headers):
                pass
        self.assertEqual(cm.exception.code, 4401)
        self.assertEqual(wt._auth_fail_total, 0)


if __name__ == "__main__":
    unittest.main()
