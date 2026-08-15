"""Route-level tests for the web transport: the /welcome landing mount, the
webui root mount, token auth on /api/*, the CIDR guard, and the /api/status
and /api/agents contracts the UI polls. All offline (TestClient, no daemon).

Run:  cd ~/ymir && .venv/bin/python -m unittest tests.test_web_routes -v
"""

from __future__ import annotations

import time
import unittest

from starlette.testclient import TestClient

from ymir.config import Config, WebCfg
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
        return {
            "total_messages": 3,
            "last_24h": 1,
            "facts": 2,
            "learnings": 4,
            "pinned_learnings": 1,
        }

    def history(self, chat_id, limit=50):
        return []


class FakeBrain:
    usage = None


class FakeKernel:
    """Enough of Kernel for the routes: list() of as_dict()-shaped rows."""

    def __init__(self, agents):
        self._agents = agents

    def list(self, limit=50):
        return self._agents[:limit]


class FakeDispatcher:
    catalog = [
        {"intent": "chat", "description": "general conversation"},
        {"intent": "music_download", "description": "fetch a track"},
    ]

    async def handle(self, msg, send):  # pragma: no cover - not hit here
        pass


class FakeCtx:
    def __init__(self, kernel=None):
        self.brain = FakeBrain()
        self.tasks = FakeTasks()
        self.memory = FakeMemory()
        self.kernel = kernel
        self.extras = {}
        self.approvals = None

    async def notify(self, chat_id, reply):  # pragma: no cover
        pass


def make_client(kernel=None, client=OK_CLIENT):
    cfg = Config(web=WebCfg(token=TOKEN))
    wt = WebTransport(cfg, FakeDispatcher(), FakeCtx(kernel=kernel))
    return TestClient(wt.app, client=client)


class StaticMountTest(unittest.TestCase):
    def test_root_serves_webui(self):
        r = make_client().get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("ymir-sigil", r.text)

    # These assert the mount serves the landing page, not what it says. The
    # copy is public-facing and gets rewritten; pinning a test to a phrase
    # from it means a wording change reads as a broken route.
    def test_welcome_serves_landing(self):
        r = make_client().get("/welcome/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<!DOCTYPE html>", r.text)
        self.assertIn("adeptti", r.text)
        self.assertNotIn("Alikhan Makhamadaliev", r.text)

    def test_welcome_without_slash_resolves(self):
        # follow_redirects is on by default; the mount must resolve
        r = make_client().get("/welcome")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<!DOCTYPE html>", r.text)
        self.assertIn("adeptti", r.text)

    def test_manifest_served_without_token(self):
        r = make_client().get("/manifest.json")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Ymir", r.text)
        self.assertIn("standalone", r.text)


class CidrGuardTest(unittest.TestCase):
    def test_disallowed_ip_is_rejected_everywhere(self):
        c = make_client(client=("8.8.8.8", 40000))
        self.assertEqual(c.get("/").status_code, 403)
        self.assertEqual(c.get("/welcome/").status_code, 403)
        self.assertEqual(
            c.get("/api/status",
                  headers={"Authorization": f"Bearer {TOKEN}"}).status_code,
            403,
        )


class ApiAuthTest(unittest.TestCase):
    def test_status_requires_token(self):
        c = make_client()
        self.assertEqual(c.get("/api/status").status_code, 401)
        self.assertEqual(
            c.get("/api/status",
                  headers={"Authorization": "Bearer nope"}).status_code,
            401,
        )

    def test_status_with_bearer_token(self):
        r = make_client().get(
            "/api/status", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(len(body["plugins"]), 2)
        # additive: count for the UI strip (full catalog stays for now)
        self.assertEqual(body["plugins_count"], 2)
        self.assertIn("version", body)
        self.assertIn("provider", body)
        self.assertEqual(body["memory"]["learnings"], 4)
        # additive field for the UI status strip
        self.assertGreaterEqual(body["uptime"], 0)

    def test_status_with_query_token(self):
        r = make_client().get(f"/api/status?token={TOKEN}")
        self.assertEqual(r.status_code, 200)


class StatusStatsCacheTest(unittest.TestCase):
    def test_memory_stats_shared_across_polls(self):
        # stats() runs sync sqlite scans on the loop, so repeated status
        # polls inside the ~10s TTL must reuse one computation.
        cfg = Config(web=WebCfg(token=TOKEN))
        ctx = FakeCtx()
        calls = {"n": 0}
        real_stats = ctx.memory.stats

        def counting_stats():
            calls["n"] += 1
            return real_stats()

        ctx.memory.stats = counting_stats
        wt = WebTransport(cfg, FakeDispatcher(), ctx)
        c = TestClient(wt.app, client=OK_CLIENT)
        auth = {"Authorization": f"Bearer {TOKEN}"}
        for _ in range(3):
            r = c.get("/api/status", headers=auth)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["memory"]["learnings"], 4)
        self.assertEqual(calls["n"], 1)
        # age the cached entry past the TTL: the next poll recomputes
        ts, body = wt._stats_cache
        wt._stats_cache = (ts - 11.0, body)
        c.get("/api/status", headers=auth)
        self.assertEqual(calls["n"], 2)


class AgentsRouteTest(unittest.TestCase):
    def test_agents_lists_mlfq_fields(self):
        kernel = FakeKernel([
            {"id": "aa11", "name": "scan feeds", "state": "queued",
             "level": 2, "queued": 100.0, "dispatched": None,
             "elapsed": 4.0, "goal": "scan feeds", "result": None},
            {"id": "bb22", "name": "price check", "state": "running",
             "level": 0, "queued": 90.0, "dispatched": 90.5,
             "elapsed": 12.0, "goal": "price check", "result": None},
        ])
        r = make_client(kernel=kernel).get(
            "/api/agents", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 200)
        agents = r.json()["agents"]
        self.assertEqual(len(agents), 2)
        states = {a["id"]: a["state"] for a in agents}
        self.assertEqual(states["aa11"], "queued")
        levels = {a["id"]: a["level"] for a in agents}
        self.assertEqual(levels["aa11"], 2)
        self.assertEqual(levels["bb22"], 0)

    def test_agents_503_without_kernel(self):
        r = make_client(kernel=None).get(
            "/api/agents", headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(r.status_code, 503)

    def test_agents_requires_token(self):
        r = make_client(kernel=FakeKernel([])).get("/api/agents")
        self.assertEqual(r.status_code, 401)


class FileServingConfinementTest(unittest.TestCase):
    """/api/file must serve only Ymir's own output tree (WORK), never arbitrary
    $HOME files like config.json (which holds the web token), chat.db, or keys."""

    def test_file_under_work_is_served(self):
        import uuid
        from ymir.config import WORK
        WORK.mkdir(parents=True, exist_ok=True)
        p = WORK / f"test-{uuid.uuid4().hex}.txt"
        p.write_text("hello")
        try:
            r = make_client().get(f"/api/file?path={p}&token={TOKEN}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.text, "hello")
        finally:
            p.unlink(missing_ok=True)

    def test_file_outside_work_is_forbidden(self):
        # A tracked file at ROOT (~/ymir), NOT under WORK — must be refused.
        # This used to point at config.json, which is gitignored: on a fresh
        # clone the path does not resolve and the endpoint answers 404 before
        # it ever reaches the confinement check, so the test passed for the
        # wrong reason locally and failed outright for anyone else. README.md
        # is tracked, so it is always there to be refused.
        from ymir.config import ROOT
        outside = ROOT / "README.md"
        r = make_client().get(f"/api/file?path={outside}&token={TOKEN}")
        self.assertEqual(r.status_code, 403)

    def test_home_traversal_is_forbidden(self):
        r = make_client().get(f"/api/file?path=/etc/hosts&token={TOKEN}")
        self.assertEqual(r.status_code, 403)


class IpAllowTest(unittest.TestCase):
    def test_ipv6_mapped_ipv4_is_normalized(self):
        import ipaddress
        from ymir.transports.web import _ip_allowed
        nets = [ipaddress.ip_network("100.64.0.0/10")]  # tailnet range
        # a plain tailnet IP and its IPv6-mapped form must both be allowed
        self.assertTrue(_ip_allowed("100.64.0.42", nets))
        self.assertTrue(_ip_allowed("::ffff:100.64.0.42", nets))
        # something outside the range stays rejected in both forms
        self.assertFalse(_ip_allowed("8.8.8.8", nets))
        self.assertFalse(_ip_allowed("::ffff:8.8.8.8", nets))

    def test_garbage_ip_is_rejected(self):
        from ymir.transports.web import _ip_allowed
        self.assertFalse(_ip_allowed("not-an-ip", []))


class RateLimiterTest(unittest.TestCase):
    def test_allows_up_to_max_then_blocks(self):
        from ymir.transports.web import _RateLimiter
        rl = _RateLimiter(3, 60.0)
        self.assertTrue(rl.allow("k", 0.0))
        self.assertTrue(rl.allow("k", 1.0))
        self.assertTrue(rl.allow("k", 2.0))
        self.assertFalse(rl.allow("k", 3.0))  # 4th within the window

    def test_window_slides(self):
        from ymir.transports.web import _RateLimiter
        rl = _RateLimiter(2, 10.0)
        self.assertTrue(rl.allow("k", 0.0))
        self.assertTrue(rl.allow("k", 1.0))
        self.assertFalse(rl.allow("k", 2.0))
        self.assertTrue(rl.allow("k", 12.0))  # first two have aged out

    def test_keys_are_independent(self):
        from ymir.transports.web import _RateLimiter
        rl = _RateLimiter(1, 60.0)
        self.assertTrue(rl.allow("a", 0.0))
        self.assertTrue(rl.allow("b", 0.0))
        self.assertFalse(rl.allow("a", 1.0))


class _FakeProc:
    def __init__(self, n):
        self.n = n

    def as_dict(self):
        return {"id": f"p{self.n}", "state": "queued"}


class FakeSpawnKernel(FakeKernel):
    def __init__(self):
        super().__init__([])
        self._n = 0

    def spawn(self, goal, owner=""):
        self._n += 1
        return _FakeProc(self._n)


class SpawnRateLimitTest(unittest.TestCase):
    def test_spawn_is_rate_limited(self):
        c = make_client(kernel=FakeSpawnKernel())
        headers = {"Authorization": f"Bearer {TOKEN}"}
        body = {"goal": "run a real background task now", "session": "s1"}
        codes = [
            c.post("/api/agents", json=body, headers=headers).status_code
            for _ in range(12)
        ]
        # the limiter is 10 per 60s per session — the first 10 pass, then 429
        self.assertEqual(codes[:10], [200] * 10)
        self.assertIn(429, codes[10:])


# --------------------------------------------------------------------------
# hardening additions: host validation, auth-failure throttling, upload
# limits/retention, remote-control gating, limiter keying + bounding
# --------------------------------------------------------------------------

AUTH = {"Authorization": f"Bearer {TOKEN}"}


class SyncTasks(FakeTasks):
    """FakeTasks plus the awaitable run_sync the remote endpoints use."""

    async def run_sync(self, fn, *a, **kw):
        return fn(*a, **kw)


class FakeApprovals:
    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    async def ask(self, chat_id, question, notify):
        self.asked.append((chat_id, question))
        return self.answer


def make_wt(kernel=None, client=OK_CLIENT, extras=None, approvals=None, **web_kw):
    """Build the transport AND return it, so tests can reach counters and
    patch instance hooks (_screenshot / _do_action)."""
    from ymir.config import Config, WebCfg
    cfg = Config(web=WebCfg(token=TOKEN, **web_kw))
    ctx = FakeCtx(kernel=kernel)
    ctx.tasks = SyncTasks()
    ctx.extras = extras or {}
    ctx.approvals = approvals
    wt = WebTransport(cfg, FakeDispatcher(), ctx)
    return wt, TestClient(wt.app, client=client)


class HostGuardTest(unittest.TestCase):
    """DNS-rebinding defense: only localhost, IP-literal hosts inside
    allow_cidrs, and cfg.web.allowed_hosts names are served."""

    def test_rebound_dns_name_is_rejected_everywhere(self):
        c = make_client()
        self.assertEqual(
            c.get("/", headers={"Host": "evil.example"}).status_code, 400)
        self.assertEqual(
            c.get("/api/status",
                  headers={"Host": "evil.example", **AUTH}).status_code,
            400,
        )

    def test_tailnet_ip_literal_host_is_served(self):
        r = make_client().get(
            "/api/status", headers={"Host": "100.64.0.42:8787", **AUTH})
        self.assertEqual(r.status_code, 200)

    def test_localhost_host_is_served(self):
        r = make_client().get(
            "/api/status", headers={"Host": "localhost:8787", **AUTH})
        self.assertEqual(r.status_code, 200)

    def test_ip_literal_outside_cidrs_is_rejected(self):
        r = make_client().get(
            "/api/status", headers={"Host": "8.8.8.8:8787", **AUTH})
        self.assertEqual(r.status_code, 400)

    def test_configured_allowed_host_is_served(self):
        _, c = make_wt(allowed_hosts=("my-mac.tailnet.ts.net",))
        r = c.get("/api/status",
                  headers={"Host": "my-mac.tailnet.ts.net:8787", **AUTH})
        self.assertEqual(r.status_code, 200)

    def test_missing_host_header_fails_closed(self):
        from ymir.transports.web import _host_allowed
        self.assertFalse(_host_allowed("", [], frozenset()))


class AccessGateTest(unittest.TestCase):
    """Cloudflare Access hostname (2026-08-03): traffic proxied through the
    Access-gated public hostname carries the real client IP (uvicorn trusts
    the loopback proxy's forwarded header), which the CIDR allowlist would
    reject. The bypass demands a VERIFIED Access JWT — RS256 signature
    against the team keys, pinned audience, issuer, expiry, and owner
    email. A fabricated or forged header must fail: presence proves
    nothing (that is the whole point — a deleted Access app fails closed).
    A VERIFIED identity authenticates /api and /ws on its own (owner SSO,
    2026-08-04); every failure shape above stays rejected."""

    PUBLIC = ("2601:14f:8005:cca0::1234", 40000)
    TEAM = "team.cloudflareaccess.com"
    AUD = "aud-tag-0123456789abcdef"
    EMAIL = "owner@example.com"

    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives.asymmetric import rsa
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def _mint(self, key=None, email=None, aud=None, iss=None, exp_delta=300):
        import jwt as pyjwt
        now = int(time.time())
        payload = {
            "email": email or self.EMAIL,
            "aud": aud or self.AUD,
            "iss": iss or f"https://{self.TEAM}",
            "iat": now,
            "exp": now + exp_delta,
        }
        return pyjwt.encode(payload, key or self.key, algorithm="RS256")

    def _client(self, **overrides):
        kw = dict(
            access_hostname="ymir.example.com",
            access_team_domain=self.TEAM,
            access_aud=self.AUD,
            access_email=self.EMAIL,
        )
        kw.update(overrides)
        wt, c = make_wt(client=self.PUBLIC, **kw)
        # Preset the JWKS client so no network fetch happens: verification
        # runs the REAL PyJWT decode against our test public key.
        from types import SimpleNamespace
        wt._jwks_client = SimpleNamespace(
            get_signing_key_from_jwt=lambda tok: SimpleNamespace(
                key=self.key.public_key()
            )
        )
        return wt, c

    def _get(self, c, token):
        headers = {"Host": "ymir.example.com"}
        if token is not None:
            headers["Cf-Access-Jwt-Assertion"] = token
        return c.get("/", headers=headers)

    def test_valid_jwt_is_served(self):
        _, c = self._client()
        self.assertEqual(self._get(c, self._mint()).status_code, 200)

    def test_missing_header_is_rejected(self):
        _, c = self._client()
        self.assertEqual(self._get(c, None).status_code, 403)

    def test_garbage_token_is_rejected(self):
        _, c = self._client()
        self.assertEqual(self._get(c, "eyJ.fabricated.header").status_code, 403)

    def test_wrong_signature_is_rejected(self):
        _, c = self._client()
        forged = self._mint(key=self.other_key)
        self.assertEqual(self._get(c, forged).status_code, 403)

    def test_wrong_audience_is_rejected(self):
        _, c = self._client()
        self.assertEqual(
            self._get(c, self._mint(aud="some-other-app")).status_code, 403)

    def test_wrong_email_is_rejected(self):
        _, c = self._client()
        self.assertEqual(
            self._get(c, self._mint(email="intruder@example.com")).status_code,
            403)

    def test_expired_token_is_rejected(self):
        _, c = self._client()
        self.assertEqual(
            self._get(c, self._mint(exp_delta=-60)).status_code, 403)

    def test_partial_config_fails_closed(self):
        _, c = self._client(access_team_domain="", access_aud="",
                            access_email="")
        self.assertEqual(self._get(c, self._mint()).status_code, 403)

    def test_wrong_host_with_valid_jwt_is_rejected(self):
        _, c = self._client()
        r = c.get("/", headers={"Host": "evil.example",
                                "Cf-Access-Jwt-Assertion": self._mint()})
        self.assertIn(r.status_code, (400, 403))

    def test_api_authorized_by_verified_identity_without_app_token(self):
        # owner SSO (2026-08-04): the verified identity serves /api when the
        # browser also proves same-origin (CSRF gate on the cookie-derived
        # identity). The full accept/reject matrix lives in
        # tests.test_web_sso.
        _, c = self._client()
        r = c.get("/api/status", headers={
            "Host": "ymir.example.com",
            "Cf-Access-Jwt-Assertion": self._mint(),
            "Sec-Fetch-Site": "same-origin",
        })
        self.assertEqual(r.status_code, 200)

    def test_tailnet_path_unchanged(self):
        _, c = make_wt(access_hostname="ymir.example.com")
        self.assertEqual(c.get("/").status_code, 200)


class AuthFailureThrottleTest(unittest.TestCase):
    def test_failures_are_counted_and_throttled(self):
        wt, c = make_wt()
        bad = {"Authorization": "Bearer wrong-token"}
        codes = [c.get("/api/status", headers=bad).status_code
                 for _ in range(12)]
        # threshold is 10 per window: 401s first, then 429s — never silence
        self.assertEqual(codes[:10], [401] * 10)
        self.assertEqual(codes[10:], [429] * 2)
        self.assertEqual(wt._auth_fail_total, 12)
        self.assertEqual(wt._auth_fail_ips.get("127.0.0.1"), 12)

    def test_correct_token_is_never_throttled(self):
        # the owner must not be lockable-out by his own stale token attempts
        _, c = make_wt()
        bad = {"Authorization": "Bearer wrong-token"}
        for _ in range(15):
            c.get("/api/status", headers=bad)
        r = c.get("/api/status", headers=AUTH)
        self.assertEqual(r.status_code, 200)

    def test_status_reports_auth_failures(self):
        wt, c = make_wt()
        c.get("/api/status", headers={"Authorization": "Bearer nope"})
        body = c.get("/api/status", headers=AUTH).json()
        self.assertEqual(body["auth_failures"], 1)


class UploadLimitTest(unittest.TestCase):
    def test_upload_is_rate_limited_per_ip(self):
        _, c = make_wt()
        made = []
        try:
            codes = []
            for i in range(22):
                r = c.post("/api/upload", headers=AUTH,
                           files={"file": (f"t{i}.txt", b"hi")})
                codes.append(r.status_code)
                if r.status_code == 200:
                    made.append(r.json()["path"])
            self.assertEqual(codes[:20], [200] * 20)
            self.assertEqual(codes[20:], [429] * 2)
        finally:
            import os
            for p in made:
                try:
                    os.remove(p)
                except OSError:
                    pass


class UploadRetentionTest(unittest.TestCase):
    # Isolate every retention test to a throwaway uploads dir so the suite
    # never reads or deletes the real WORK/uploads, and eviction counts are
    # deterministic regardless of real uploads present.
    def setUp(self):
        import tempfile
        from pathlib import Path
        from unittest import mock as _mock
        from ymir.transports import web as _web
        self._uploads_tmp = tempfile.TemporaryDirectory()
        self._uploads_patch = _mock.patch.object(
            _web, "UPLOADS", Path(self._uploads_tmp.name))
        self._uploads_patch.start()

    def tearDown(self):
        self._uploads_patch.stop()
        self._uploads_tmp.cleanup()

    def _mk(self, wt, name, age_s=0.0, size=3):
        import os
        import time as _t
        from ymir.transports.web import UPLOADS
        UPLOADS.mkdir(parents=True, exist_ok=True)
        p = UPLOADS / name
        p.write_bytes(b"x" * size)
        if age_s:
            old = _t.time() - age_s
            os.utime(p, (old, old))
        return p

    def test_stale_uploads_are_pruned(self):
        wt, _ = make_wt()
        old = self._mk(wt, "prune-old.txt", age_s=8 * 86400)
        fresh = self._mk(wt, "prune-fresh.txt")
        try:
            wt._prune_uploads(force=True)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
        finally:
            old.unlink(missing_ok=True)
            fresh.unlink(missing_ok=True)

    def test_count_cap_evicts_oldest_first(self):
        from unittest import mock as _mock
        wt, _ = make_wt()
        files = [self._mk(wt, f"prune-cap-{i}.txt", age_s=3600 - i)
                 for i in range(4)]
        try:
            with _mock.patch("ymir.transports.web.UPLOAD_MAX_FILES", 2):
                wt._prune_uploads(force=True)
            # two oldest gone, two newest kept
            self.assertFalse(files[0].exists())
            self.assertFalse(files[1].exists())
            self.assertTrue(files[2].exists())
            self.assertTrue(files[3].exists())
        finally:
            for p in files:
                p.unlink(missing_ok=True)


class SpawnSessionRotationTest(unittest.TestCase):
    def test_rotating_session_does_not_reset_spawn_limit(self):
        # the limiter is keyed on the source IP, not the body's session field
        c = make_client(kernel=FakeSpawnKernel())
        codes = [
            c.post("/api/agents",
                   json={"goal": "spawn something real", "session": f"s{i}"},
                   headers=AUTH).status_code
            for i in range(12)
        ]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10:], [429] * 2)


class RemoteControlGateTest(unittest.TestCase):
    """The transport must honor extras.remote_control: disabled unless
    enabled is exactly true, denied_apps enforced, everything rate limited."""

    RC_ON = {"remote_control": {"enabled": True},
             "autonomy": {"approve_desktop_control": False}}

    async def _fake_shot(self):
        return "FAKEB64", 100, 50

    async def _fake_action(self, action, body):
        return True, ""

    def test_absent_config_fails_closed(self):
        _, c = make_wt(extras={})
        self.assertEqual(
            c.get("/api/remote/screenshot", headers=AUTH).status_code, 403)
        self.assertEqual(
            c.post("/api/remote/action", json={"action": "click"},
                   headers=AUTH).status_code, 403)

    def test_enabled_false_fails_closed(self):
        _, c = make_wt(extras={"remote_control": {"enabled": False}})
        self.assertEqual(
            c.get("/api/remote/screenshot", headers=AUTH).status_code, 403)

    def test_truthy_but_not_true_fails_closed(self):
        for bogus in ("true", 1, "yes", []):
            _, c = make_wt(extras={"remote_control": {"enabled": bogus}})
            self.assertEqual(
                c.get("/api/remote/screenshot", headers=AUTH).status_code,
                403, msg=repr(bogus))

    def test_enabled_screenshot_serves_and_rate_limits(self):
        from ymir.transports.web import _RateLimiter
        wt, c = make_wt(extras=self.RC_ON)
        wt._screenshot = self._fake_shot
        wt._screen_limiter = _RateLimiter(2, 60.0)
        r1 = c.get("/api/remote/screenshot", headers=AUTH)
        self.assertEqual(r1.status_code, 200)
        self.assertIn("FAKEB64", r1.json()["img"])
        c.get("/api/remote/screenshot", headers=AUTH)
        r3 = c.get("/api/remote/screenshot", headers=AUTH)
        self.assertEqual(r3.status_code, 429)

    def test_approval_required_but_unavailable_fails_closed(self):
        # approve_desktop_control defaults ON; with no approvals channel the
        # old code silently skipped the gate — now it must refuse
        wt, c = make_wt(extras={"remote_control": {"enabled": True}},
                        approvals=None)
        r = c.post("/api/remote/action", json={"action": "click"}, headers=AUTH)
        self.assertEqual(r.status_code, 403)

    def test_approval_denied_returns_409(self):
        wt, c = make_wt(extras={"remote_control": {"enabled": True}},
                        approvals=FakeApprovals(False))
        r = c.post("/api/remote/action", json={"action": "click"}, headers=AUTH)
        self.assertEqual(r.status_code, 409)
        self.assertTrue(r.json()["needs_approval"])

    def test_denied_app_blocks_action(self):
        from unittest import mock as _mock
        from ymir.transports import web as web_mod
        wt, c = make_wt(extras=self.RC_ON)
        wt._do_action = self._fake_action
        with _mock.patch.object(web_mod._desktop, "frontmost_app",
                                return_value="1Password"):
            r = c.post("/api/remote/action", json={"action": "click"},
                       headers=AUTH)
        self.assertEqual(r.status_code, 403)
        self.assertIn("blocked", r.json()["error"])

    def test_config_denied_app_blocks_action(self):
        from unittest import mock as _mock
        from ymir.transports import web as web_mod
        extras = {"remote_control": {"enabled": True,
                                     "denied_apps": ["Notes"]},
                  "autonomy": {"approve_desktop_control": False}}
        wt, c = make_wt(extras=extras)
        wt._do_action = self._fake_action
        with _mock.patch.object(web_mod._desktop, "frontmost_app",
                                return_value="Notes"):
            r = c.post("/api/remote/action", json={"action": "click"},
                       headers=AUTH)
        self.assertEqual(r.status_code, 403)

    def test_allowed_app_executes(self):
        from unittest import mock as _mock
        from ymir.transports import web as web_mod
        wt, c = make_wt(extras=self.RC_ON)
        wt._do_action = self._fake_action
        with _mock.patch.object(web_mod._desktop, "frontmost_app",
                                return_value="Notes"):
            r = c.post("/api/remote/action", json={"action": "click"},
                       headers=AUTH)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    def test_action_is_rate_limited(self):
        from unittest import mock as _mock
        from ymir.transports import web as web_mod
        from ymir.transports.web import _RateLimiter
        wt, c = make_wt(extras=self.RC_ON)
        wt._do_action = self._fake_action
        wt._action_limiter = _RateLimiter(1, 60.0)
        with _mock.patch.object(web_mod._desktop, "frontmost_app",
                                return_value="Notes"):
            r1 = c.post("/api/remote/action", json={"action": "click"},
                        headers=AUTH)
            r2 = c.post("/api/remote/action", json={"action": "click"},
                        headers=AUTH)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 429)


class RateLimiterBoundTest(unittest.TestCase):
    """_hits must not grow unbounded on attacker-supplied keys: stale keys
    are swept at the cap, and a full table of LIVE keys fails closed."""

    def test_stale_keys_are_swept_at_cap(self):
        from ymir.transports.web import _RateLimiter
        rl = _RateLimiter(2, 10.0, max_keys=3)
        for k in ("a", "b", "c"):
            rl.allow(k, 0.0)
        # much later: all three are stale; a new key sweeps them and passes
        self.assertTrue(rl.allow("d", 100.0))
        self.assertEqual(set(rl._hits), {"d"})

    def test_full_table_of_live_keys_fails_closed(self):
        from ymir.transports.web import _RateLimiter
        rl = _RateLimiter(2, 60.0, max_keys=3)
        for k in ("a", "b", "c"):
            self.assertTrue(rl.allow(k, 0.0))
        # window still live for all keys -> a NEW key is refused...
        self.assertFalse(rl.allow("d", 1.0))
        # ...but existing keys keep working (the owner is never locked out)
        self.assertTrue(rl.allow("a", 1.0))
        self.assertLessEqual(len(rl._hits), 3)


if __name__ == "__main__":
    unittest.main()
