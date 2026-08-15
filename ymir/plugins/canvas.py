"""canvas — "what's due" from the Canvas LMS REST API + a daily deadline brief.

Intent "canvas". At startup, if configured, a daily briefing job is registered
that pushes the same "due in the next 7 days" list to the iMessage self-chat.

Configuration lives in config.json extras under the "canvas" key:

    "canvas": {
        "base_url": "https://canterbury.instructure.com",  // no trailing /api
        "token": "<personal access token>",   // Canvas > Account > Settings >
                                              // New Access Token
        "days": 7,           // optional — briefing window (default 7)
        "brief_hour": 8      // optional — local hour for the daily job (default 8)
    }

If creds are absent nothing crashes: the handler returns a friendly
enable-message and no scheduler job is registered. We never hit the network
unless both a base URL and a token are configured. All HTTP is stdlib urllib,
timeout-bounded and lightly paginated, and runs off the event loop via
ctx.tasks.run_sync.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .. import log
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("canvas")

# Network bounds. Canvas can be slow; keep timeouts modest and pages few.
TIMEOUT = 15
MAX_COURSES = 50
MAX_PAGES = 5
PER_PAGE = 100

ENABLE_MESSAGE = (
    'Canvas needs creds. Add a "canvas" block with base_url and token to '
    "config.json (Canvas > Account > Settings > New Access Token)."
)


class CanvasError(RuntimeError):
    """A clearly-attributable Canvas API failure (auth, transport, bad JSON)."""


# --------------------------------------------------------------------------- #
# REST client (ported from jarvis.canvas; creds injected, not read from env)
# --------------------------------------------------------------------------- #

class CanvasClient:
    def __init__(self, base_url: str, token: str):
        self.base = self._clean_base(base_url)
        self.token = token.strip()

    @staticmethod
    def _clean_base(raw: str) -> str:
        """Trim trailing slash / '/api' suffixes off the base URL."""
        raw = (raw or "").strip().rstrip("/")
        for suffix in ("/api/v1", "/api"):
            if raw.endswith(suffix):
                raw = raw[: -len(suffix)].rstrip("/")
        return raw

    # --- low-level ---------------------------------------------------- #

    def _build_url(self, path: str, query: Optional[Dict[str, Any]] = None) -> str:
        if not self.base:
            raise CanvasError("no base_url in the canvas config")
        p = path if path.startswith("/") else "/" + path
        if not p.startswith("/api/"):
            p = "/api/v1" + p
        url = self.base + p
        if query:
            # doseq=True so list values (include[]=a&include[]=b) expand.
            url += "?" + urllib.parse.urlencode(query, doseq=True)
        return url

    @staticmethod
    def _next_link(headers: Any) -> Optional[str]:
        """Parse the RFC5988 Link header for rel="next" (Canvas pagination)."""
        link = headers.get("Link") or headers.get("link")
        if not link:
            return None
        for part in link.split(","):
            segs = part.split(";")
            if len(segs) < 2:
                continue
            url = segs[0].strip().strip("<>")
            for attr in segs[1:]:
                if attr.strip().lower() in ('rel="next"', "rel=next"):
                    return url
        return None

    @staticmethod
    def _pin_next(next_url: Optional[str], origin_url: str) -> Optional[str]:
        """Origin-pin a server-supplied next-page URL.

        The Link header comes from the HTTP response, and _get re-sends the
        Bearer token to whatever URL it is handed — so a malicious/compromised
        response naming another host would walk off with the credential.
        Only follow rel="next" when its scheme AND host:port exactly match the
        request we just made; anything else ends pagination (fail closed,
        keep the pages we already have). The dropped host is logged, never
        the full URL (query strings can carry tokens).
        """
        if not next_url:
            return None
        try:
            nxt = urllib.parse.urlsplit(next_url)
            org = urllib.parse.urlsplit(origin_url)
        except ValueError:
            return None
        if (nxt.scheme.lower(), nxt.netloc.lower()) != (org.scheme.lower(), org.netloc.lower()):
            _log.warning(
                "canvas: dropping cross-origin next-page link (host %r != %r)",
                nxt.netloc, org.netloc,
            )
            return None
        return next_url

    def _get(self, url: str) -> tuple[Any, Any]:
        """GET with the Bearer token. Returns (parsed_json, headers)."""
        if not self.token:
            raise CanvasError("no token in the canvas config")
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read().decode("utf-8")
                headers = r.headers
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise CanvasError(
                    "Canvas rejected the token (401). Check it in config.json."
                ) from None
            if e.code == 403:
                raise CanvasError(
                    "Canvas said forbidden (403). The token may lack scope."
                ) from None
            raise CanvasError(f"Canvas API HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise CanvasError(f"Canvas API unreachable: {e}") from None
        try:
            return json.loads(raw), headers
        except ValueError:
            raise CanvasError("Canvas returned non-JSON data") from None

    def _get_paginated(self, url: str, *, max_pages: int = MAX_PAGES) -> List[Any]:
        """Follow rel="next" up to max_pages, concatenating list responses.

        Every followed URL is origin-pinned to the page we just fetched (see
        _pin_next) so the Bearer token can only ever be sent to the configured
        Canvas host."""
        out: List[Any] = []
        pages = 0
        cur: Optional[str] = url
        while cur and pages < max_pages:
            data, headers = self._get(cur)
            if isinstance(data, list):
                out.extend(data)
            else:  # unexpected single object — wrap it
                out.append(data)
            cur = self._pin_next(self._next_link(headers), cur)
            pages += 1
        return out

    # --- domain: courses + assignments -------------------------------- #

    def _active_courses(self) -> List[Dict[str, Any]]:
        url = self._build_url(
            "/courses", {"enrollment_state": "active", "per_page": PER_PAGE}
        )
        courses = self._get_paginated(url)
        out: List[Dict[str, Any]] = []
        for c in courses:
            if isinstance(c, dict) and c.get("id") is not None:
                out.append(c)
            if len(out) >= MAX_COURSES:
                break
        return out

    def upcoming(self, days: int = 7) -> List[Dict[str, Any]]:
        """Assignments due within `days` days, sorted ascending.

        Each item: {"course": str, "title": str, "due": datetime (UTC)}.
        """
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=days)
        items: List[Dict[str, Any]] = []

        for course in self._active_courses():
            cid = course.get("id")
            cname = _course_name(course)
            # bucket=upcoming + order_by=due_at narrows the list server-side.
            url = self._build_url(
                f"/courses/{cid}/assignments",
                {"bucket": "upcoming", "order_by": "due_at", "per_page": PER_PAGE},
            )
            try:
                assignments = self._get_paginated(url, max_pages=2)
            except CanvasError:
                # One bad/locked course shouldn't sink the whole briefing.
                continue
            for a in assignments:
                if not isinstance(a, dict):
                    continue
                due = _parse_due(a.get("due_at"))
                if due is None or not (now <= due <= horizon):
                    continue
                items.append(
                    {
                        "course": cname,
                        "title": str(a.get("name") or "Untitled"),
                        "due": due,
                    }
                )

        items.sort(key=lambda it: it["due"])
        return items

    def upcoming_detailed(self, days: int = 4) -> List[Dict[str, Any]]:
        """Like upcoming(), plus ids and the caller's own submission state.

        Each item: {"course", "course_id", "assignment_id", "title",
        "due" (datetime UTC), "submitted" (bool), "points_possible",
        "html_url"}. Used by deadline_watch (skip submitted work) and
        assignment_helper (fetch detail by id).
        """
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=days)
        items: List[Dict[str, Any]] = []
        for course in self._active_courses():
            cid = course.get("id")
            cname = _course_name(course)
            url = self._build_url(
                f"/courses/{cid}/assignments",
                {
                    "bucket": "upcoming",
                    "order_by": "due_at",
                    "per_page": PER_PAGE,
                    "include[]": "submission",
                },
            )
            try:
                assignments = self._get_paginated(url, max_pages=2)
            except CanvasError:
                # One bad/locked course shouldn't sink the whole check.
                continue
            for a in assignments:
                if not isinstance(a, dict):
                    continue
                due = _parse_due(a.get("due_at"))
                if due is None or not (now <= due <= horizon):
                    continue
                items.append(
                    {
                        "course": cname,
                        "course_id": cid,
                        "assignment_id": a.get("id"),
                        "title": str(a.get("name") or "Untitled"),
                        "due": due,
                        "submitted": _is_submitted(a.get("submission")),
                        "points_possible": a.get("points_possible"),
                        "html_url": str(a.get("html_url") or ""),
                    }
                )
        items.sort(key=lambda it: it["due"])
        return items

    def assignment_detail(self, course_id: Any, assignment_id: Any) -> Dict[str, Any]:
        """One full assignment object (description, rubric when attached)."""
        url = self._build_url(f"/courses/{course_id}/assignments/{assignment_id}")
        data, _headers = self._get(url)
        if not isinstance(data, dict):
            raise CanvasError("Canvas returned a non-object assignment")
        return data


# --------------------------------------------------------------------------- #
# pure helpers
# --------------------------------------------------------------------------- #

def _parse_due(due_at: Optional[str]) -> Optional[datetime]:
    """Canvas due_at is ISO-8601 UTC like '2026-09-18T23:59:00Z'."""
    if not due_at:
        return None
    s = due_at.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _is_submitted(submission: Any) -> bool:
    """True when the caller's own submission is in a turned-in state."""
    if not isinstance(submission, dict):
        return False
    if submission.get("submitted_at"):
        return True
    return str(submission.get("workflow_state") or "") in (
        "submitted",
        "graded",
        "pending_review",
    )


def _course_name(course: Dict[str, Any]) -> str:
    return str(
        course.get("name") or course.get("course_code") or f"Course {course.get('id')}"
    )


def _fmt_due(due: datetime, now: Optional[datetime] = None) -> str:
    """A compact, human due string: 'Mon Jun 15, 23:59 (in 6d)'."""
    now = now or datetime.now(timezone.utc)
    local = due.astimezone()  # render in the machine's local tz
    secs = (due - now).total_seconds()
    if secs < 0:
        rel = "overdue"
    else:
        d = int(secs // 86400)
        h = int((secs % 86400) // 3600)
        rel = f"in {d}d" if d >= 1 else (f"in {h}h" if h >= 1 else "soon")
    return local.strftime("%a %b %d, %H:%M") + f" ({rel})"


def build_briefing(cfg: dict, days: int = 7) -> str:
    """The full "what's due" text, pinned deadline merged in. Never raises.

    Blocking (urllib) — call via ctx.tasks.run_sync. Returns the friendly
    enable-message when creds are missing.
    """
    base = str(cfg.get("base_url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not (base and token):
        return ENABLE_MESSAGE

    now = datetime.now(timezone.utc)
    try:
        items = list(CanvasClient(base, token).upcoming(days=days))
    except CanvasError as e:
        return f"Couldn't reach Canvas: {e}"
    except Exception as e:  # noqa: BLE001 — never crash a job / handler
        return f"Couldn't reach Canvas ({e})."

    items.sort(key=lambda it: it["due"])

    if not items:
        return f"Nothing due in the next {days} days. 🎉"

    lines = [f"📌 Due in the next {days} days:"]
    for it in items:
        marker = "📍 " if it.get("pinned") else "• "
        lines.append(f"{marker}{it['course']}: {it['title']} due {_fmt_due(it['due'], now)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class CanvasPlugin(Plugin):
    name = "canvas"
    intents = ("canvas",)
    description = (
        "Canvas LMS deadlines: what assignments are due soon"
        " (\"what's due\", homework/deadline briefing)."
    )
    timeout = 120.0

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("canvas", {})
        return cfg if isinstance(cfg, dict) else {}

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = self._cfg(ctx)
        try:
            days = int((params or {}).get("days") or cfg.get("days") or 7)
        except (TypeError, ValueError):
            days = 7
        text = await ctx.tasks.run_sync(build_briefing, cfg, days)
        return Reply(text=text)

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        if not (str(cfg.get("base_url") or "").strip() and str(cfg.get("token") or "").strip()):
            _log.info("canvas not configured, daily brief not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            return
        try:
            hour = int(cfg.get("brief_hour", 8))
        except (TypeError, ValueError):
            hour = 8

        async def _daily_brief() -> None:
            try:
                days = int(cfg.get("days") or 7)
            except (TypeError, ValueError):
                days = 7
            text = await ctx.tasks.run_sync(build_briefing, cfg, days)
            if not text or text == ENABLE_MESSAGE:
                return
            await ctx.notify(chat_id, Reply(text=text))

        ctx.scheduler.register("canvas_daily_brief", _daily_brief, at_hour=hour)
