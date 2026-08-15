"""WebSocket tests for the web transport (/ws): auth accept/reject paths,
constant-time token compare, per-IP rate limiting (session rotation must not
evade it), Host/Origin validation, and malformed-frame handling. All offline
(TestClient, no daemon, no dispatcher LLM calls).

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_web_ws -v
"""

from __future__ import annotations

import hmac
import unittest
from unittest import mock

from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ymir.config import Config, WebCfg
from ymir.events import Reply
from ymir.transports.web import WebTransport

TOKEN = "test-token-123"
OK_CLIENT = ("127.0.0.1", 50000)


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
    """Replies 'ok:<text>' to every dispatched message and records them —
    lets a test assert exactly which frames actually reached dispatch."""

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


def make_wt(token=TOKEN, client=OK_CLIENT, **web_kw):
    cfg = Config(web=WebCfg(token=token, **web_kw))
    dispatcher = EchoDispatcher()
    wt = WebTransport(cfg, dispatcher, FakeCtx())
    return wt, dispatcher, TestClient(wt.app, client=client)


def ws_url(session="s1", token=TOKEN):
    return f"/ws?session={session}&token={token}"


class WsAuthTest(unittest.TestCase):
    def test_valid_query_token_accepts_and_dispatches(self):
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url()) as ws:
            ws.send_text("hello")
            frame = ws.receive_json()
        self.assertEqual(frame["type"], "reply")
        self.assertEqual(frame["text"], "ok:hello")
        self.assertEqual(len(dispatcher.handled), 1)
        self.assertEqual(dispatcher.handled[0].chat_id, "web:s1")

    def test_valid_bearer_header_accepts(self):
        _, _, c = make_wt()
        with c.websocket_connect(
            "/ws?session=s1", headers={"Authorization": f"Bearer {TOKEN}"}
        ) as ws:
            ws.send_text("hi")
            self.assertEqual(ws.receive_json()["text"], "ok:hi")

    def test_wrong_token_closes_4401(self):
        wt, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(ws_url(token="wrong-token")):
                pass
        self.assertEqual(cm.exception.code, 4401)
        # the failure must be counted/logged for detection
        self.assertEqual(wt._auth_fail_total, 1)

    def test_missing_token_closes_4401(self):
        wt, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect("/ws?session=s1"):
                pass
        self.assertEqual(cm.exception.code, 4401)
        self.assertEqual(wt._auth_fail_total, 1)

    def test_empty_server_token_rejects_everything(self):
        # unconfigured token must fail closed, even for an empty supplied one
        _, _, c = make_wt(token="")
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect("/ws?session=s1&token="):
                pass
        self.assertEqual(cm.exception.code, 4401)

    def test_missing_session_closes_4401(self):
        wt, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(f"/ws?token={TOKEN}"):
                pass
        self.assertEqual(cm.exception.code, 4401)
        # a correct token with a missing session is NOT an auth failure
        self.assertEqual(wt._auth_fail_total, 0)

    def test_disallowed_ip_closes_4403(self):
        _, _, c = make_wt(client=("8.8.8.8", 40000))
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(ws_url()):
                pass
        self.assertEqual(cm.exception.code, 4403)

    def _access_wt(self):
        """Transport configured for the Access hostname with a preset JWKS
        client, so verification runs the real PyJWT decode offline."""
        import time as _time
        from types import SimpleNamespace

        import jwt as pyjwt
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wt, dispatcher, c = make_wt(
            access_hostname="ymir.example.com",
            access_team_domain="team.cloudflareaccess.com",
            access_aud="aud-tag",
            access_email="owner@example.com",
            client=("2601:14f:8005:cca0::1234", 40000),
        )
        wt._jwks_client = SimpleNamespace(
            get_signing_key_from_jwt=lambda tok: SimpleNamespace(
                key=key.public_key()
            )
        )
        now = int(_time.time())
        token = pyjwt.encode(
            {"email": "owner@example.com", "aud": "aud-tag",
             "iss": "https://team.cloudflareaccess.com",
             "iat": now, "exp": now + 300},
            key, algorithm="RS256",
        )
        return dispatcher, c, token

    def test_access_hostname_ws_connects_with_verified_jwt(self):
        # Cloudflare Access path (2026-08-03): the UI's socket must work
        # through the Access-gated hostname exactly like HTTP does.
        dispatcher, c, token = self._access_wt()
        headers = {
            "Host": "ymir.example.com",
            "Cf-Access-Jwt-Assertion": token,
            "Origin": "https://ymir.example.com",
        }
        with c.websocket_connect(ws_url(), headers=headers) as ws:
            ws.send_text("hello")
            frame = ws.receive_json()
        self.assertEqual(frame["type"], "reply")

    def test_access_hostname_ws_fabricated_header_closes_4403(self):
        _, c, _ = self._access_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(
                ws_url(),
                headers={"Host": "ymir.example.com",
                         "Cf-Access-Jwt-Assertion": "eyJ.fabricated.header"},
            ):
                pass
        self.assertEqual(cm.exception.code, 4403)

    def test_compare_is_constant_time(self):
        # the WS path must go through hmac.compare_digest, same as HTTP
        _, _, c = make_wt()
        with mock.patch(
            "ymir.transports.web.hmac.compare_digest",
            wraps=hmac.compare_digest,
        ) as spy:
            with self.assertRaises(WebSocketDisconnect):
                with c.websocket_connect(ws_url(token="wrong-token")):
                    pass
        self.assertTrue(spy.called)
        self.assertIn("wrong-token", spy.call_args[0])


class WsOriginHostTest(unittest.TestCase):
    def test_cross_site_origin_closes_4403(self):
        _, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(
                ws_url(), headers={"Origin": "http://evil.example"}
            ):
                pass
        self.assertEqual(cm.exception.code, 4403)

    def test_null_origin_closes_4403(self):
        _, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(ws_url(), headers={"Origin": "null"}):
                pass
        self.assertEqual(cm.exception.code, 4403)

    def test_tailnet_ip_origin_accepted(self):
        # the phone UI's own origin (served off the tailnet IP) must work
        _, _, c = make_wt()
        with c.websocket_connect(
            ws_url(), headers={"Origin": "http://100.64.0.42:8787"}
        ) as ws:
            ws.send_text("hi")
            self.assertEqual(ws.receive_json()["text"], "ok:hi")

    def test_rebound_host_header_closes_4403(self):
        _, _, c = make_wt()
        with self.assertRaises(WebSocketDisconnect) as cm:
            with c.websocket_connect(
                ws_url(), headers={"Host": "evil.example:8787"}
            ):
                pass
        self.assertEqual(cm.exception.code, 4403)


class WsRateLimitTest(unittest.TestCase):
    def test_limit_hits_after_20_messages(self):
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url()) as ws:
            for i in range(20):
                ws.send_text(f"m{i}")
                self.assertEqual(ws.receive_json()["text"], f"ok:m{i}")
            ws.send_text("m20")
            frame = ws.receive_json()
        self.assertIn("Too many messages", frame["text"])
        self.assertEqual(len(dispatcher.handled), 20)

    def test_rotating_session_does_not_reset_limit(self):
        # the limiter is keyed on the source IP: a second socket with a fresh
        # client-chosen session from the SAME address stays limited
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url(session="a")) as ws:
            for i in range(20):
                ws.send_text(f"m{i}")
                ws.receive_json()
        with c.websocket_connect(ws_url(session="b")) as ws2:
            ws2.send_text("evade")
            frame = ws2.receive_json()
        self.assertIn("Too many messages", frame["text"])
        self.assertEqual(len(dispatcher.handled), 20)


class WsMalformedFrameTest(unittest.TestCase):
    def test_protocol_frames_never_dispatch(self):
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url()) as ws:
            ws.send_text('{"type":"ping"}')          # wrong type -> dropped
            ws.send_text('{"type":"msg","text":"br')  # broken JSON -> dropped
            ws.send_text("")                           # empty -> ignored
            ws.send_text("real message")
            frame = ws.receive_json()
        # the FIRST reply is for the real message: nothing before it dispatched
        self.assertEqual(frame["text"], "ok:real message")
        self.assertEqual(len(dispatcher.handled), 1)

    def test_binary_frame_keeps_socket_open(self):
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url()) as ws:
            ws.send_bytes(b"\x00\x01\x02")
            ws.send_text("after binary")
            frame = ws.receive_json()
        self.assertEqual(frame["text"], "ok:after binary")
        self.assertEqual(len(dispatcher.handled), 1)

    def test_invalid_attachment_paths_are_stripped(self):
        _, dispatcher, c = make_wt()
        with c.websocket_connect(ws_url()) as ws:
            ws.send_text('{"type":"msg","text":"see","attachments":["/etc/passwd"]}')
            frame = ws.receive_json()
        self.assertEqual(frame["text"], "ok:see")
        self.assertEqual(dispatcher.handled[0].attachments, [])


if __name__ == "__main__":
    unittest.main()
