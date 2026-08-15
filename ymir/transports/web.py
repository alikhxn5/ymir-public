"""Web transport — FastAPI app + uvicorn serving the phone UI over Tailscale.

Local-only by policy: an ASGI middleware rejects any client IP outside
cfg.web.allow_cidrs (localhost + the Tailscale CGNAT range by default), and
every /api/* and /ws request additionally requires the bearer token from
cfg.web.token or a VERIFIED Cloudflare Access identity (owner SSO, see
_via_access). Static assets get the CIDR + Host checks only, so the phone
can load the shell before it has entered the token.

Hardening layers (each fails closed):
- Host-header validation on every request (HTTP and WS) kills DNS-rebinding:
  only "localhost", IP-literal hosts inside allow_cidrs, and names listed in
  cfg.web.allowed_hosts are served. WS also validates the Origin header.
- Token compares are constant-time (hmac.compare_digest) on both HTTP and WS.
- Failed auth is logged (source IP, path, reason — NEVER the token) and
  counted; an IP over the failure threshold gets 429 instead of more tries.
- All rate limiters are keyed on the source IP — something the client cannot
  rotate — and the limiter table is bounded (stale keys swept, hard cap).
- /api/upload is rate limited and WORK/uploads is pruned (age + size + count
  caps) so unbounded uploads can't fill the disk.
- /api/remote/* honors extras.remote_control: disabled unless
  remote_control.enabled is exactly true, denied_apps/allowed_apps are
  enforced against the frontmost app, and both endpoints are rate limited.
- Access-authenticated /api requests must also prove same-origin
  (Sec-Fetch-Site, or an Origin/Referer naming the Access hostname): the
  edge injects the identity header from an ambient browser cookie, so
  without this proof a hostile page could drive blind cross-site calls
  with the owner's identity. Identity verification is lazy and memoized
  per request; tailnet and loopback traffic never triggers JWKS or RS256
  work.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections import deque
from pathlib import Path

try:  # required only when cfg.web.access_hostname is configured
    import jwt as _pyjwt
    from jwt import PyJWKClient as _PyJWKClient
except ImportError:  # pragma: no cover — absent lib means the gate fails closed
    _pyjwt = None
    _PyJWKClient = None

from fastapi import FastAPI, File, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import ymir

from .. import log, provider_health
from ..config import ROOT, WORK, Config
from ..events import Message, Reply
from ..plugins import _desktop

_log = log.get("web")

WEBUI = ROOT / "webui"
LANDING = ROOT / "landing"
HEARTBEAT = ROOT / ".heartbeat"
HOME = Path.home().resolve()
UPLOADS = (WORK / "uploads").resolve()

MAX_UPLOAD = 50 * 1024 * 1024  # 50 MB cap for phone attachments

# WORK/uploads retention: uploads are one-shot attachments, not a document
# store. Anything older than the TTL is pruned, and the directory is bounded
# by total bytes and file count (oldest evicted first).
UPLOAD_TTL_S = 7 * 86400
UPLOAD_MAX_BYTES = 1024 ** 3  # 1 GiB
UPLOAD_MAX_FILES = 500

# Hostnames accepted in the Host header besides IP literals inside
# allow_cidrs and cfg.web.allowed_hosts entries. "testserver" is Starlette's
# TestClient default; it is not a resolvable public DNS name (no TLD), so a
# DNS-rebinding page cannot mint it — same trade-off Django makes.
_ALLOWED_HOST_NAMES = frozenset({"localhost", "testserver"})

# Per-IP failed-auth threshold: after this many failures inside the window
# the IP gets 429 instead of further 401s. A request with the CORRECT token
# is never throttled, so the owner cannot lock himself out.
AUTH_FAIL_MAX = 10
AUTH_FAIL_WINDOW_S = 300.0
_AUTH_FAIL_IP_CAP = 256  # bound the per-IP counter dict

_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tiff"}
_AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".aiff", ".aif", ".ogg", ".flac", ".caf"}


def _kind_for(name: str) -> str:
    ext = Path(name).suffix.lower()
    if ext in _IMAGE_EXT:
        return "image"
    if ext in _AUDIO_EXT:
        return "audio"
    return "file"


def _safe_name(name: str) -> str:
    """Strip directory components and unsafe chars from an uploaded filename."""
    base = os.path.basename(name or "").strip() or "file"
    base = base.replace("\x00", "")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    return safe[:120] or "file"


# ------------------------------------------------------------- capabilities

# Ordered keyword map: intent-name substring -> category. First hit wins; the
# order defines category precedence so an intent lands in one bucket only.
_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("Media", ("music", "song", "track", "playlist", "sound", "audio", "video",
               "movie", "film", "youtube", "photo", "image", "camera")),
    ("Files", ("file", "upload", "download", "convert", "pdf", "doc", "folder",
               "sandbox")),
    ("Research/School", ("research", "search", "paper", "cite", "lit", "school",
                         "study", "class", "homework", "summar", "read", "wiki")),
    ("Commerce", ("buy", "shop", "order", "price", "cart", "purchase", "deal",
                  "amazon", "store", "pay")),
    ("Life", ("remind", "schedule", "calendar", "event", "note", "todo", "task",
              "weather", "message", "text", "email", "call", "contact")),
    ("System", ("remote", "mac", "desktop", "control", "screen", "status",
                "system", "shell", "run", "exec", "config")),
]


def _label_for(intent: str) -> str:
    """A short human title from an intent id like 'music_download'."""
    words = re.split(r"[_\-\s]+", intent.strip())
    return " ".join(w.capitalize() for w in words if w) or intent


def _category_for(intent: str) -> str:
    low = intent.lower()
    for name, keys in _CATEGORY_RULES:
        if any(k in low for k in keys):
            return name
    return "Other"


def _hint_for(intent: str, description: str) -> str:
    """An example message the user could send to trigger this intent."""
    label = _label_for(intent).lower()
    return f"{label}: {description[:60].rstrip('. ')}" if description else label


def _parse_networks(cidrs) -> list:
    nets = []
    for c in cidrs:
        try:
            nets.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            _log.error("bad CIDR in web.allow_cidrs: %r", c)
    return nets


def _ip_allowed(ip_str: str, nets: list) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    # normalize IPv6-mapped IPv4 (::ffff:100.x.y.z) to plain IPv4
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in n for n in nets)


def _split_host(header: str) -> str:
    """The bare hostname from a Host header value: strips the port, lowers
    case, unwraps a bracketed IPv6 literal. '' if it can't be parsed."""
    h = (header or "").strip().lower()
    if h.startswith("["):  # [::1]:8787
        end = h.find("]")
        return h[1:end] if end > 0 else ""
    if h.count(":") == 1:  # host:port
        return h.rsplit(":", 1)[0]
    return h


def _host_allowed(header: str, nets: list, extra: frozenset) -> bool:
    """Host-header validation (DNS-rebinding defense). A rebinding page can
    point its OWN dns name at this listener and pass the source-IP check —
    but its requests carry the attacker's name in Host. Only 'localhost',
    explicitly configured names (cfg.web.allowed_hosts), and IP-LITERAL
    hosts inside allow_cidrs are served. Empty/garbage Host fails closed."""
    host = _split_host(header)
    if not host:
        return False
    if host in _ALLOWED_HOST_NAMES or host in extra:
        return True
    return _ip_allowed(host, nets)


def _same_origin_ok(headers, access_host: str) -> bool:
    """CSRF proof for Access-authenticated /api requests. The Cloudflare
    edge injects Cf-Access-Jwt-Assertion from the browser's ambient
    CF_Authorization cookie, so a verified identity alone cannot prove the
    owner's own page sent the request; a hostile cross-site page could
    have. Accept only requests the browser marks same-origin
    (Sec-Fetch-Site), or whose Origin or Referer names the Access hostname
    itself. The first of Origin/Referer present decides; absent evidence
    fails closed. Token-authenticated requests never need this proof: the
    Authorization header already forces a CORS preflight cross-site."""
    sfs = (headers.get("sec-fetch-site", "") or "").strip().lower()
    if sfs == "same-origin":
        return True
    for name in ("origin", "referer"):
        val = (headers.get(name, "") or "").strip()
        if not val:
            continue
        try:
            got = (urllib.parse.urlsplit(val).hostname or "").lower()
        except ValueError:
            return False
        return bool(access_host) and got == access_host
    return False


class _RateLimiter:
    """Per-key sliding-window limiter. Each dispatched chat message / spawned
    agent costs a `claude -p` quota call, so a stuck client or a loop must not
    fire them unbounded. In-memory and monotonic-clock based (single process).

    Keys MUST be values the client cannot freely rotate (source IP), and the
    table is bounded: stale keys are swept when the cap is hit, and if the
    table is still full of LIVE keys a new key is refused — fail closed —
    so a key stream can never grow memory unbounded."""

    def __init__(self, max_events: int, per_seconds: float, max_keys: int = 1024):
        self.max = max_events
        self.per = per_seconds
        self.max_keys = max_keys
        self._hits: dict[str, deque] = {}

    def _sweep(self, now: float) -> None:
        """Drop keys whose newest hit already aged out of the window."""
        stale = [k for k, dq in self._hits.items()
                 if not dq or now - dq[-1] > self.per]
        for k in stale:
            del self._hits[k]

    def allow(self, key: str, now: float) -> bool:
        dq = self._hits.get(key)
        if dq is None:
            if len(self._hits) >= self.max_keys:
                self._sweep(now)
                if len(self._hits) >= self.max_keys:
                    return False  # table full of live keys — fail closed
            dq = self._hits[key] = deque()
        while dq and now - dq[0] > self.per:
            dq.popleft()
        if len(dq) >= self.max:
            return False
        dq.append(now)
        return True


class WebTransport:
    """Serves the web UI, the chat WebSocket, and the status/history REST API."""

    def __init__(self, cfg: Config, dispatcher, ctx):
        self.cfg = cfg
        self.dispatcher = dispatcher
        self.ctx = ctx
        self._started = time.time()  # transport boot; /api/status reports uptime
        self._nets = _parse_networks(cfg.web.allow_cidrs)
        self._extra_hosts = frozenset(
            str(h).strip().lower()
            for h in getattr(cfg.web, "allowed_hosts", ()) or ()
            if str(h).strip()
        )
        # chat_id ("web:<session>") -> live sockets for that session
        self._sockets: dict[str, set[WebSocket]] = {}
        # sessions ("web:<session>") that have approved live remote control
        self._remote_approved: set[str] = set()
        # Each dispatched message / spawned agent costs a claude -p call — cap
        # the rate so a runaway client can't drain the Max quota. All limiter
        # keys are the SOURCE IP: a client can rotate its session string at
        # will, but not the address the TCP connection actually came from.
        self._ws_limiter = _RateLimiter(20, 60.0)
        self._spawn_limiter = _RateLimiter(10, 60.0)
        self._upload_limiter = _RateLimiter(20, 60.0)
        self._screen_limiter = _RateLimiter(90, 60.0)   # UI polls every 1.5s
        self._action_limiter = _RateLimiter(60, 60.0)
        self._fail_limiter = _RateLimiter(AUTH_FAIL_MAX, AUTH_FAIL_WINDOW_S)
        # failed-auth detection: total + per-IP counters (bounded), surfaced
        # via /api/status ("auth_failures") and structured warn/error logs.
        self._auth_fail_total = 0
        self._auth_fail_ips: dict[str, int] = {}
        # Cloudflare Access JWKS client — built lazily on first verified
        # request (fetching the team certs needs the network).
        self._jwks_client = None
        self._jwks_lock = threading.Lock()
        self._last_prune = 0.0  # uploads-dir prune throttle
        self._stats_cache = None  # /api/status memory stats: (monotonic ts, dict)
        self.app = self._build_app()

    # ---------------------------------------------------------- auth failures

    def _host_ok(self, header: str) -> bool:
        return _host_allowed(header, self._nets, self._extra_hosts)

    async def _via_access(self, headers) -> bool:
        """True when the request wears the Cloudflare-Access-gated public
        hostname AND carries a VERIFIED Access identity token: RS256
        signature against the team's published keys, audience pinned to
        the Access application, issuer pinned to the team, expiry
        enforced, and the email claim pinned to the owner. Presence of the
        header alone proves nothing — a fabricated header must fail here
        (that is what keeps a deleted/loosened Access app from silently
        exposing the IP gate). Partial config or a missing PyJWT install
        also fails closed. A True result authenticates /api and /ws on its
        own (owner SSO, 2026-08-04); every other request shape keeps the
        app token requirement."""
        cfgw = self.cfg.web
        access_host = (getattr(cfgw, "access_hostname", "") or "").strip().lower()
        team = (getattr(cfgw, "access_team_domain", "") or "").strip().lower()
        aud = (getattr(cfgw, "access_aud", "") or "").strip()
        email = (getattr(cfgw, "access_email", "") or "").strip().lower()
        if not (access_host and team and aud and email):
            return False
        host = (headers.get("host", "") or "").split(":", 1)[0].strip().lower()
        if host != access_host:
            return False
        token = headers.get("cf-access-jwt-assertion", "") or ""
        if not token or _pyjwt is None:
            if token and _pyjwt is None:
                _log.error(
                    "access jwt present but PyJWT is not installed — "
                    "failing closed; pip install PyJWT cryptography"
                )
            return False
        loop = asyncio.get_running_loop()
        try:
            claims = await loop.run_in_executor(
                None, self._verify_access_jwt, token, team, aud
            )
        except Exception as e:  # noqa: BLE001 — ANY verification error = reject
            _log.warning("access jwt rejected %s", log.kv(err=type(e).__name__))
            return False
        return str(claims.get("email", "")).strip().lower() == email

    def _verify_access_jwt(self, token: str, team: str, aud: str) -> dict:
        """Blocking: verify one Access JWT against the team JWKS (fetched
        lazily, cached ~12h by PyJWKClient). Raises on any failure."""
        if self._jwks_client is None:
            with self._jwks_lock:
                if self._jwks_client is None:
                    if _PyJWKClient is None:
                        raise RuntimeError("PyJWT not installed")
                    self._jwks_client = _PyJWKClient(
                        f"https://{team}/cdn-cgi/access/certs",
                        cache_keys=True, lifespan=43200, timeout=10,
                    )
        key = self._jwks_client.get_signing_key_from_jwt(token)
        return _pyjwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=aud,
            issuer=f"https://{team}",
            options={"require": ["exp", "iat", "aud", "iss"]},
        )

    def _note_auth_failure(self, ip: str, path: str, reason: str) -> bool:
        """Log + count one failed auth attempt. Returns True when this IP is
        over the failure threshold (the caller should answer 429). NEVER logs
        or stores the supplied token — only ip/path/reason/counts."""
        self._auth_fail_total += 1
        if ip in self._auth_fail_ips or len(self._auth_fail_ips) < _AUTH_FAIL_IP_CAP:
            self._auth_fail_ips[ip] = self._auth_fail_ips.get(ip, 0) + 1
        _log.warning("auth failure %s", log.kv(
            ip=ip, path=path, reason=reason,
            ip_count=self._auth_fail_ips.get(ip, 0),
            total=self._auth_fail_total,
        ))
        throttled = not self._fail_limiter.allow(ip, time.monotonic())
        if throttled:
            _log.error("auth failures throttled %s", log.kv(
                ip=ip, max=AUTH_FAIL_MAX, window_s=int(AUTH_FAIL_WINDOW_S)))
        return throttled

    # ------------------------------------------------------------- app setup

    def _build_app(self) -> FastAPI:
        app = FastAPI(title="Ymir", docs_url=None, redoc_url=None, openapi_url=None)
        token = self.cfg.web.token

        @app.middleware("http")
        async def guard(request: Request, call_next):
            client = request.client.host if request.client else ""
            host_header = request.headers.get("host", "")
            # Cloudflare Access identity, resolved lazily and at most once
            # per request: only a branch that cannot pass any cheaper way
            # pays for verification, and a Host that differs from the
            # Access hostname short-circuits to False before _via_access
            # (and therefore any JWKS or RS256 work) is ever invoked. See
            # _via_access for the verification argument.
            access_host = (getattr(self.cfg.web, "access_hostname", "")
                           or "").strip().lower()
            via_access: bool | None = None

            async def _access_ok() -> bool:
                nonlocal via_access
                if via_access is None:
                    if access_host and _split_host(host_header) == access_host:
                        via_access = await self._via_access(request.headers)
                    else:
                        via_access = False
                return via_access

            if not _ip_allowed(client, self._nets) and not await _access_ok():
                _log.warning("rejected ip %s for %s", client, request.url.path)
                return JSONResponse({"error": "forbidden"}, status_code=403)
            # Host validation on EVERY path (DNS rebinding also targets the
            # static shell + authenticated API alike).
            if not self._host_ok(host_header) and not await _access_ok():
                _log.warning("rejected host %s", log.kv(
                    ip=client, host=host_header[:120], path=request.url.path))
                return JSONResponse({"error": "bad host"}, status_code=400)
            if request.url.path.startswith("/api/"):
                auth = request.headers.get("authorization", "")
                supplied = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
                if not supplied:
                    # deprecated fallback — the UI now sends the Authorization
                    # header; ?token= remains so old clients / media URLs work
                    supplied = request.query_params.get("token", "")
                # constant-time compare so a wrong token can't be recovered byte
                # by byte via response-timing analysis
                token_ok = bool(token) and hmac.compare_digest(supplied, token)
                if not token_ok and not await _access_ok():
                    # A verified identity authenticates on its own (owner
                    # SSO, 2026-08-04). A presented Access JWT that failed
                    # verification counts with its own reason, so the per-IP
                    # throttle covers forged assertions too.
                    if (access_host and _split_host(host_header) == access_host
                            and request.headers.get("cf-access-jwt-assertion")):
                        reason = "bad-access-jwt"
                    else:
                        reason = "bad-token" if supplied else "no-token"
                    if self._note_auth_failure(client, request.url.path, reason):
                        return JSONResponse(
                            {"error": "too many failed auth attempts"},
                            status_code=429,
                        )
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                if not token_ok and not _same_origin_ok(request.headers,
                                                        access_host):
                    # Reaching here means the request authenticated via the
                    # Access identity, and that identity rides an ambient
                    # cookie, so the browser must prove the owner's own page
                    # sent it (see _same_origin_ok). Not throttled: these
                    # requests come from the owner's browser and IP, and a
                    # counter here would let a hostile tab lock the owner
                    # out of his own API.
                    _log.warning("rejected cross-site %s", log.kv(
                        ip=client, path=request.url.path,
                        sfs=request.headers.get("sec-fetch-site", "")[:40],
                        origin=request.headers.get("origin", "")[:120]))
                    return JSONResponse(
                        {"error": "cross-site request refused"},
                        status_code=403,
                    )
                # Reject oversized uploads on the declared Content-Length BEFORE
                # Starlette spools the whole multipart body to disk (the in-handler
                # cap only runs after the body is already received).
                if request.url.path == "/api/upload":
                    clen = request.headers.get("content-length", "")
                    if clen.isdigit() and int(clen) > MAX_UPLOAD + 1024 * 1024:
                        return JSONResponse(
                            {"error": "file too large (max 50MB)"}, status_code=413
                        )
            return await call_next(request)

        # ----------------------------------------------------------- REST

        @app.get("/api/status")
        async def status():
            heartbeat_age = None
            try:
                heartbeat_age = round(time.time() - HEARTBEAT.stat().st_mtime, 1)
            except OSError:
                pass
            usage = None
            if getattr(self.ctx.brain, "usage", None):
                try:
                    usage = self.ctx.brain.usage.today()
                except Exception:  # noqa: BLE001
                    _log.exception("usage.today failed")
            # memory.stats() runs five sync sqlite queries on the event loop
            # (same-thread connection, so no run_sync); the UI pollers hit
            # this up to 12x/min, so they share one result behind a short TTL.
            now = time.monotonic()
            if self._stats_cache is None or now - self._stats_cache[0] > 10.0:
                self._stats_cache = (now, self.ctx.memory.stats())
            return {
                "heartbeat_age": heartbeat_age,
                "plugins": self.dispatcher.catalog,
                # additive: count for the UI strip. The catalog above is
                # static and heavy; it stays until no client reads it.
                "plugins_count": len(self.dispatcher.catalog),
                "tasks": self.ctx.tasks.list(),
                "running": self.ctx.tasks.running(),
                "usage": usage,
                "memory": self._stats_cache[1],
                # Process-wide Claude CLI dependency state. This is already
                # redacted before persistence and /api/status is owner-authenticated.
                "provider": provider_health.status(),
                "version": ymir.__version__,
                # additive: seconds since the web transport came up, for the
                # UI status strip. Existing clients ignore it.
                "uptime": round(time.time() - self._started, 1),
                # additive: failed-auth counter since boot (detection surface;
                # authenticated-only endpoint, so this leaks nothing outward).
                "auth_failures": self._auth_fail_total,
            }

        @app.get("/api/history")
        async def history(session: str, limit: int = 50):
            return self.ctx.memory.history(f"web:{session}", limit=limit)

        @app.post("/api/tasks/{task_id}/cancel")
        async def cancel_task(task_id: str):
            return {"cancelled": self.ctx.tasks.cancel(task_id)}

        @app.get("/api/file")
        async def get_file(path: str):
            try:
                p = Path(path).expanduser().resolve(strict=True)
            except OSError:
                return JSONResponse({"error": "not found"}, status_code=404)
            # Confine to Ymir's own output tree (WORK) — NOT all of $HOME, which
            # would let an authenticated request read config.json (the web token
            # itself), chat.db, ~/.ssh, cloud creds, etc. Every file the UI
            # legitimately fetches — uploads and generated media/sites — lives
            # under WORK. realpath is resolved above, so symlinks can't escape.
            if not p.is_file() or not p.is_relative_to(WORK):
                return JSONResponse({"error": "forbidden path"}, status_code=403)
            return FileResponse(p, filename=p.name)

        # --------------------------------------------------------- uploads

        @app.post("/api/upload")
        async def upload(request: Request, file: UploadFile = File(...)):
            # Rate limit on the source IP: 50 MB per request with an
            # unbounded request COUNT is a disk-filler even authenticated.
            client = request.client.host if request.client else ""
            if not self._upload_limiter.allow(client, time.monotonic()):
                return JSONResponse(
                    {"error": "rate limited: too many uploads, wait a minute"},
                    status_code=429,
                )
            data = await file.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                return JSONResponse(
                    {"error": "file too large (max 50MB)"}, status_code=413
                )
            UPLOADS.mkdir(parents=True, exist_ok=True)
            self._prune_uploads()  # bounded retention: age + bytes + count
            name = _safe_name(file.filename or "file")
            dest = UPLOADS / f"{uuid.uuid4().hex}-{name}"
            try:
                dest.write_bytes(data)
            except OSError as e:
                _log.error("upload write failed: %s", e)
                return JSONResponse({"error": "write failed"}, status_code=500)
            return {"name": name, "path": str(dest), "kind": _kind_for(name)}

        # ---------------------------------------------------- capabilities

        @app.get("/api/capabilities")
        async def capabilities():
            grouped: dict[str, list[dict]] = {}
            order: list[str] = []
            for entry in self.dispatcher.catalog:
                intent = entry.get("intent", "")
                description = entry.get("description", "")
                cat = _category_for(intent)
                if cat not in grouped:
                    grouped[cat] = []
                    order.append(cat)
                grouped[cat].append({
                    "intent": intent,
                    "label": _label_for(intent),
                    "description": description,
                    "hint": _hint_for(intent, description),
                })
            return {"categories": [
                {"name": name, "items": grouped[name]} for name in order
            ]}

        # --------------------------------------------------------- agents

        def _kernel_or_503():
            """Return (kernel, None) or (None, JSONResponse 503)."""
            kernel = getattr(self.ctx, "kernel", None)
            if kernel is None:
                return None, JSONResponse(
                    {"error": "kernel unavailable"}, status_code=503
                )
            return kernel, None

        @app.get("/api/agents")
        async def agents_list():
            kernel, err = _kernel_or_503()
            if err:
                return err
            return {"agents": kernel.list(30)}

        @app.post("/api/agents")
        async def agents_spawn(request: Request):
            kernel, err = _kernel_or_503()
            if err:
                return err
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            if not isinstance(body, dict):
                body = {}
            goal = self._clean_goal(body.get("goal"))
            if goal is None:
                return JSONResponse(
                    {"error": "goal must be text. tell the agent what to do"},
                    status_code=400,
                )
            session = str(body.get("session", "") or "").strip()
            owner = f"web:{session}" if session else "web:"
            # limit keyed on the SOURCE IP — `session` comes from the request
            # body, so keying on it would let a client rotate past the cap
            client = request.client.host if request.client else ""
            if not self._spawn_limiter.allow(client, time.monotonic()):
                return JSONResponse(
                    {"error": "rate limited: too many agents, wait a minute"},
                    status_code=429,
                )
            proc = kernel.spawn(goal, owner=owner)
            return proc.as_dict()

        @app.post("/api/agents/{agent_id}/kill")
        async def agents_kill(agent_id: str):
            kernel, err = _kernel_or_503()
            if err:
                return err
            return {"ok": kernel.kill(agent_id)}

        @app.get("/api/agents/{agent_id}")
        async def agents_get(agent_id: str):
            kernel, err = _kernel_or_503()
            if err:
                return err
            proc = kernel.table.get(agent_id)
            if proc is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            data = proc.as_dict()
            data["logs"] = proc.logs(30)
            return data

        # ----------------------------------------------------- remote ctrl

        @app.get("/api/remote/screenshot")
        async def remote_screenshot(request: Request):
            # Read-only (no approval prompt), but the screen can show anything
            # that's open — so it still requires remote_control.enabled: true
            # and is rate limited. Fails closed when the block is absent.
            client = request.client.host if request.client else ""
            if not self._remote_enabled():
                return JSONResponse(
                    {"error": "remote control disabled (set remote_control.enabled)"},
                    status_code=403,
                )
            if not self._screen_limiter.allow(client, time.monotonic()):
                return JSONResponse({"error": "rate limited"}, status_code=429)
            try:
                img_b64, w, h = await self._screenshot()
            except Exception as e:  # noqa: BLE001
                _log.error("screenshot failed: %s", e)
                return JSONResponse({"error": str(e)}, status_code=500)
            return {"img": f"data:image/png;base64,{img_b64}", "w": w, "h": h}

        @app.post("/api/remote/action")
        async def remote_action(request: Request, session: str = Query("")):
            # Gates, in order (each fails closed):
            #   1. extras.remote_control.enabled must be exactly true
            #   2. per-IP rate limit
            #   3. session approval when autonomy.approve_desktop_control
            #      is true/absent — and REFUSED if approvals are unavailable
            #   4. denied_apps / allowed_apps checked against the frontmost
            #      app, using _desktop's app policy (the one source of truth)
            client = request.client.host if request.client else ""
            if not self._remote_enabled():
                return JSONResponse(
                    {"error": "remote control disabled (set remote_control.enabled)"},
                    status_code=403,
                )
            if not self._action_limiter.allow(client, time.monotonic()):
                return JSONResponse({"error": "rate limited"}, status_code=429)
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001
                body = {}
            if not isinstance(body, dict):
                body = {}
            chat_id = f"web:{session}" if session else "web:"

            gate = bool(
                self.ctx.extras.get("autonomy", {}).get("approve_desktop_control", True)
            )
            if gate:
                if self.ctx.approvals is None:
                    # approval required but nothing can ask — refuse, never
                    # silently skip the gate (the old code failed OPEN here)
                    return JSONResponse(
                        {"error": "approval required but approvals unavailable"},
                        status_code=403,
                    )
                if chat_id not in self._remote_approved:
                    ok = await self.ctx.approvals.ask(
                        chat_id,
                        "Allow the web app to control this Mac?",
                        self.ctx.notify,
                    )
                    if not ok:
                        return JSONResponse(
                            {"needs_approval": True, "ok": False}, status_code=409
                        )
                    self._remote_approved.add(chat_id)

            rc = self._remote_cfg()
            allowed = [str(a) for a in (rc.get("allowed_apps") or [])]
            denied = ([str(d) for d in (rc.get("denied_apps") or [])]
                      + _desktop.DEFAULT_DENIED_APPS)
            front = await self.ctx.tasks.run_sync(_desktop.frontmost_app)
            if not _desktop.app_allowed(front, allowed, denied):
                _log.warning("remote action blocked %s", log.kv(
                    ip=client, front=front or "unknown"))
                return JSONResponse(
                    {"ok": False,
                     "error": f"blocked: {front or 'unknown app'} is frontmost"},
                    status_code=403,
                )

            action = str(body.get("action", "")).strip()
            try:
                ok, err = await self._do_action(action, body)
            except Exception as e:  # noqa: BLE001
                _log.error("remote action failed: %s", e)
                return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
            if not ok:
                return JSONResponse(
                    {"ok": False, "error": err or "unsupported action"},
                    status_code=400,
                )
            return {"ok": True}

        # ------------------------------------------------------ WebSocket

        @app.websocket("/ws")
        async def ws(websocket: WebSocket, session: str = Query(""), token_q: str = Query("", alias="token")):
            client = websocket.client.host if websocket.client else ""
            host_header = websocket.headers.get("host", "")
            # Same lazy memoized Access verification as the HTTP guard, so
            # the two gates agree: a Host that differs from the Access
            # hostname short-circuits to False and tailnet sockets never
            # trigger JWKS or RS256 work.
            access_host = (getattr(self.cfg.web, "access_hostname", "")
                           or "").strip().lower()
            via_access: bool | None = None

            async def _access_ok() -> bool:
                nonlocal via_access
                if via_access is None:
                    if access_host and _split_host(host_header) == access_host:
                        via_access = await self._via_access(websocket.headers)
                    else:
                        via_access = False
                return via_access

            if not _ip_allowed(client, self._nets) and not await _access_ok():
                _log.warning("ws rejected %s", log.kv(ip=client, reason="bad-ip"))
                await websocket.close(code=4403)
                return
            # Same DNS-rebinding defenses as HTTP: the @app.middleware("http")
            # guard never runs for websocket scope, so check Host here, plus
            # Origin (browsers always send it on WS) against the same policy.
            if not self._host_ok(host_header) and not await _access_ok():
                _log.warning("ws rejected %s", log.kv(
                    ip=client, reason="bad-host", host=host_header[:120]))
                await websocket.close(code=4403)
                return
            origin = websocket.headers.get("origin", "")
            if origin:
                try:
                    o_host = urllib.parse.urlsplit(origin).hostname or ""
                except ValueError:
                    o_host = ""
                origin_ok = self._host_ok(o_host) or (
                    o_host.lower() == access_host and await _access_ok()
                )
                if not origin_ok:
                    _log.warning("ws rejected %s", log.kv(
                        ip=client, reason="bad-origin", origin=origin[:120]))
                    await websocket.close(code=4403)
                    return
            auth = websocket.headers.get("authorization", "")
            supplied = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else token_q
            # constant-time compare — consistent with the HTTP guard, so the
            # WS path can't be used to recover the token via timing either
            token_ok = bool(self.cfg.web.token) and hmac.compare_digest(
                supplied, self.cfg.web.token)
            if not token_ok and not await _access_ok():
                # A verified owner identity opens the socket without the app
                # token (owner SSO, 2026-08-04). Every other shape keeps the
                # token gate and shares the per-IP failure window with HTTP,
                # so brute forcing via the WS query param throttles /api/*
                # too.
                self._note_auth_failure(
                    client, "/ws", "bad-token" if supplied else "no-token")
                await websocket.close(code=4401)
                return
            if not session:
                _log.warning("ws rejected %s", log.kv(ip=client, reason="no-session"))
                await websocket.close(code=4401)
                return

            await websocket.accept()
            chat_id = f"web:{session}"
            self._sockets.setdefault(chat_id, set()).add(websocket)
            _log.info("ws open %s", log.kv(chat=chat_id, ip=client))

            async def send(reply: Reply) -> None:
                await self._broadcast(chat_id, reply)

            try:
                while True:
                    try:
                        raw = (await websocket.receive_text()).strip()
                    except (KeyError, RuntimeError):
                        # a binary (non-text) frame — ignore it and keep the
                        # socket open instead of tearing the connection down.
                        # WebSocketDisconnect is a different type and still
                        # propagates to close cleanly.
                        continue
                    if not raw:
                        continue
                    text, attachments = self._parse_inbound(raw)
                    if not text and not attachments:
                        continue
                    # keyed on the SOURCE IP, not the session: rotating the
                    # client-chosen session string must not reset the limit
                    if not self._ws_limiter.allow(client, time.monotonic()):
                        await send(Reply(
                            text="⏳ Too many messages at once. Give me a moment to catch up."
                        ))
                        continue
                    msg = Message(
                        chat_id=chat_id,
                        text=text,
                        source="web",
                        attachments=attachments,
                    )
                    await self.dispatcher.handle(msg, send)
            except WebSocketDisconnect:
                pass
            finally:
                peers = self._sockets.get(chat_id)
                if peers:
                    peers.discard(websocket)
                    if not peers:
                        self._sockets.pop(chat_id, None)
                _log.info("ws closed %s", log.kv(chat=chat_id))

        # landing page at /welcome. Mounted BEFORE the "/" webui mount so its
        # routes win the match. Same CIDR guard as every request (the
        # middleware runs on all paths); token only guards /api and /ws.
        @app.get("/welcome", include_in_schema=False)
        async def welcome_slash():
            # the bare path must land too; the mount only matches /welcome/*
            return RedirectResponse("/welcome/")

        app.mount("/welcome", StaticFiles(directory=str(LANDING), html=True), name="landing")
        # static UI last so /api, /ws and /welcome win the route match
        app.mount("/", StaticFiles(directory=str(WEBUI), html=True), name="webui")
        return app

    # --------------------------------------------------------------- inbound

    def _valid_attachment(self, path: str) -> str | None:
        """Return the resolved path iff it is a real file under WORK/uploads,
        else None. Rejects traversal / anything outside the uploads dir."""
        try:
            p = Path(str(path)).expanduser().resolve(strict=True)
        except (OSError, ValueError):
            return None
        if not p.is_file() or not p.is_relative_to(UPLOADS):
            return None
        return str(p)

    @staticmethod
    def _clean_goal(goal) -> str | None:
        """Validate an agent goal from an untrusted JSON body. Returns the
        trimmed string, or None if it isn't a string or is too short. A
        non-string (list/dict/number) is REJECTED, never str()-coerced into a
        garbage goal like "['not', 'a', 'string']"."""
        if not isinstance(goal, str):
            return None
        goal = goal.strip()
        return goal if len(goal) >= 4 else None

    def _parse_inbound(self, raw: str) -> tuple[str, list[str]]:
        """Accept either a bare text frame (back-compat) or a JSON frame
        {type:"msg", text, attachments:[...]}. Returns (text, [valid paths]).

        A malformed or non-"msg" PROTOCOL frame (anything carrying a "type"
        marker) is DROPPED, never dispatched — every dispatched message costs
        a claude -p routing call, so a buggy client must not be able to burn
        Max quota on garbage. Human text that merely starts with '{' (no
        "type" marker) still goes through as a normal message."""
        text, attachments = raw, []
        if raw.startswith("{"):
            import json
            try:
                obj = json.loads(raw)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("type") == "msg":
                text = str(obj.get("text", "") or "").strip()
                for a in obj.get("attachments", []) or []:
                    valid = self._valid_attachment(a)
                    if valid:
                        attachments.append(valid)
                    else:
                        _log.warning("rejected attachment path: %r", a)
            elif isinstance(obj, dict) or '"type"' in raw:
                _log.warning("dropped malformed protocol frame: %.80r", raw)
                return "", []
        return text, attachments

    # ------------------------------------------------------ upload retention

    def _prune_uploads(self, force: bool = False) -> None:
        """Bounded retention for WORK/uploads: drop files older than
        UPLOAD_TTL_S, then evict oldest-first past UPLOAD_MAX_BYTES /
        UPLOAD_MAX_FILES. Best-effort, throttled to once a minute."""
        now = time.time()
        if not force and now - self._last_prune < 60:
            return
        self._last_prune = now
        entries: list[tuple[float, int, str]] = []
        try:
            with os.scandir(UPLOADS) as it:
                for e in it:
                    try:
                        if not e.is_file(follow_symlinks=False):
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entries.append((st.st_mtime, st.st_size, e.path))
        except OSError:
            return  # uploads dir missing/unreadable — nothing to prune
        entries.sort()  # oldest first
        removed = 0
        keep: list[tuple[float, int, str]] = []
        for mtime, size, path in entries:
            if now - mtime > UPLOAD_TTL_S:
                try:
                    os.remove(path)
                    removed += 1
                except OSError:
                    pass
            else:
                keep.append((mtime, size, path))
        total = sum(s for _, s, _ in keep)
        while keep and (total > UPLOAD_MAX_BYTES or len(keep) > UPLOAD_MAX_FILES):
            _, size, path = keep.pop(0)
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
            total -= size
        if removed:
            _log.info("pruned uploads %s", log.kv(removed=removed, kept=len(keep)))

    # -------------------------------------------------------- remote control

    def _remote_cfg(self) -> dict:
        rc = self.ctx.extras.get("remote_control")
        return rc if isinstance(rc, dict) else {}

    def _remote_enabled(self) -> bool:
        """Transport-level remote control switch. FAIL CLOSED: the endpoints
        work only when config.json has remote_control.enabled set to exactly
        true — an absent block, absent key, or any non-true value disables
        them (the old code ignored this switch entirely)."""
        return self._remote_cfg().get("enabled") is True

    async def _screenshot(self) -> tuple[str, int, int]:
        """Capture the main display -> (base64 png, pixel_w, pixel_h). Runs the
        blocking screencapture/sips off the event loop via ctx.tasks.run_sync."""
        controller = _desktop.DesktopController(tmpdir=tempfile.gettempdir())
        shot = await self.ctx.tasks.run_sync(controller.screenshot)
        try:
            if shot.path and os.path.exists(shot.path):
                os.remove(shot.path)
        except OSError:
            pass
        return shot.b64, shot.img_w, shot.img_h

    async def _do_action(self, action: str, body: dict) -> tuple[bool, str]:
        """Map a web remote-control action to _desktop primitives, off-loop."""
        controller = _desktop.DesktopController()

        def _int(key: str, default: int = 0) -> int:
            try:
                return int(body.get(key, default) or default)
            except (TypeError, ValueError):
                return default

        if action == "click":
            return await self.ctx.tasks.run_sync(
                controller.click, _int("x"), _int("y")
            )
        if action == "type":
            return await self.ctx.tasks.run_sync(
                controller.type_text, str(body.get("text", ""))
            )
        if action == "key":
            return await self.ctx.tasks.run_sync(
                controller.key, str(body.get("key", ""))
            )
        if action == "scroll":
            direction = str(body.get("direction", "down"))
            amount = _int("amount", 3) or 3
            return await self.ctx.tasks.run_sync(
                controller.scroll, direction, amount
            )
        return False, f"unsupported action: {action!r}"

    # -------------------------------------------------------------- outbound

    def _frame(self, reply: Reply, kind: str = "") -> dict:
        """One outbound frame.

        `type` says whether this frame ENDS the request or merely updates it,
        because the client cannot tell from the text and must not guess from
        arrival order:
          - "reply"   — the answer. Exactly one per handled message.
          - "interim" — an ack/progress line (`Reply.interim`).
          - "notice"  — proactive delivery: an approval prompt, a scheduler
                        job, an agent report. Answers no pending request.
        """
        files = []
        for f in reply.files:
            p = Path(f)
            files.append({"name": p.name, "url": f"/api/file?path={urllib.parse.quote(str(p))}"})
        if not kind:
            kind = "interim" if reply.interim else "reply"
        return {"type": kind, "text": reply.text, "files": files}

    async def _broadcast(self, chat_id: str, reply: Reply, kind: str = "") -> None:
        frame = self._frame(reply, kind)
        dead = []
        for sock in list(self._sockets.get(chat_id, ())):
            try:
                await sock.send_json(frame)
            except Exception:  # noqa: BLE001 — a dropped phone must not raise
                dead.append(sock)
        for sock in dead:
            self._sockets.get(chat_id, set()).discard(sock)

    async def push(self, chat_id: str, reply: Reply) -> None:
        """Proactive delivery (ctx.notify): approvals, scheduler jobs, progress.

        Always a "notice": nobody is waiting on it as the answer to a message
        they just sent. An approval prompt in particular arrives DURING a
        request and must not be mistaken for its completion.
        """
        await self._broadcast(chat_id, reply, kind="notice")

    # ------------------------------------------------------------------- run

    async def run(self) -> None:
        import uvicorn

        config = uvicorn.Config(
            self.app,
            host=self.cfg.web.host,
            port=self.cfg.web.port,
            log_level="warning",
        )
        server = uvicorn.Server(config)
        _log.info("web ui on http://%s:%d", self.cfg.web.host, self.cfg.web.port)
        await server.serve()
