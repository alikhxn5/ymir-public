"""instagram — read your Instagram performance via the OFFICIAL Instagram API.

Ymir NEVER logs in with a password and never scrapes (that violates Instagram's
ToS and risks a ban). It uses Meta's official **Instagram API with Instagram
Login** (Path A, graph.instagram.com) — a Creator/Business account only, NO
Facebook Page required. The token lives in the macOS Keychain (never chat,
config, or repo). READ-ONLY: followers, reach, and per-reel/post insights so
Ymir can give data-grounded growth advice (see the `igrowth` plugin).

Setup (one time — see the message Ymir sends when it's not connected).
Ymir auto-refreshes the 60-day token (~every 45 days) so it doesn't lapse; the
refresh job is only registered once a token actually exists in the Keychain, so
an unconfigured checkout schedules nothing and calls nothing.

No account identity lives in this file. Config in config.json extras
"instagram" — both keys optional, both default empty:
  {
    "handle": "@yourhandle",   # only used to personalize the setup message
    "ig_user_id": "<numeric id>"  # else auto-discovered via GET /me
  }
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import log
from ..config import DATA, _keychain_secret
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("instagram")

# Path A — Instagram API with Instagram Login (no Facebook Page needed).
GRAPH_BASE = "https://graph.instagram.com"
TOKEN_SERVICE = "ymir-instagram-token"
TOKEN_ACCOUNT = "ymir"
STATE_PATH = DATA / "instagram_state.json"
REFRESH_AFTER_DAYS = 45  # long-lived tokens last 60d; refresh well before

# Read scopes (the manage_insights scope was added Mar 2025).
SCOPES = "instagram_business_basic,instagram_business_manage_insights"

def _setup_text(handle: str) -> str:
    """The one-time connect walkthrough. The account is named only if config
    supplies a handle."""
    account = handle if handle else "your Instagram account"
    return (
        "📸 Instagram isn't connected yet. For your account's safety I use Meta's"
        " OFFICIAL Instagram API — never a password login or scraping (that risks a"
        " ban). One-time setup (no Facebook Page needed):\n\n"
        f"1. In the IG app, switch {account} to a Creator account"
        " (Settings → Account type and tools → Switch to professional account).\n"
        "2. At developers.facebook.com → Create App (Business) → add product"
        " “Instagram” → “Instagram API with Instagram Login”.\n"
        "3. Add your IG account as an Instagram Tester and accept the invite in the"
        " IG app (Settings → Apps and websites).\n"
        "4. Authorize with scopes instagram_business_basic +"
        " instagram_business_manage_insights, exchange the code for a 60-day"
        " long-lived token (I can do the two token exchanges if you paste the code"
        " + app secret once).\n"
        "5. Store ONLY the long-lived token in Keychain (in Terminal — keeps it out"
        " of our chat):\n"
        "   security add-generic-password -s ymir-instagram-token -a ymir -w 'TOKEN'\n"
        "6. Restart Ymir (or run /deploy) so the auto-refresh job picks the token"
        " up.\n\n"
        "Then say “instagram” and I'll pull your reach, followers, and top reels."
        " Want me to walk you through any step?"
    )


def _cfg(ctx: Context) -> dict:
    c = ctx.extras.get("instagram", {})
    return c if isinstance(c, dict) else {}


def _handle(cfg: dict) -> str:
    v = cfg.get("handle")
    return v.strip() if isinstance(v, str) and v.strip() else ""


def _graph_get(path: str, params: dict, token: str) -> dict:
    """One Instagram Graph GET (relative path). Blocking — via run_sync."""
    return _graph_get_abs(f"{GRAPH_BASE}/{path.lstrip('/')}", {**params, "access_token": token})


def _graph_get_abs(url: str, params: dict) -> dict:
    full = url + "?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(full, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:  # noqa: BLE001
            return {"error": {"message": f"HTTP {e.code}"}}
    except Exception as e:  # noqa: BLE001
        return {"error": {"message": str(e)}}


def _resolve_ig_id(token: str, configured: str) -> tuple[str, str]:
    """(ig_user_id, error). Path A: GET /me?fields=user_id,username."""
    if configured:
        return str(configured), ""
    data = _graph_get("me", {"fields": "user_id,username"}, token)
    if "error" in data:
        return "", data["error"].get("message", "unknown error")
    uid = data.get("user_id") or data.get("id")
    if uid:
        return str(uid), ""
    return "", "couldn't resolve your Instagram user id from the token."


def _fetch_overview(token: str, ig_id: str) -> dict:
    prof = _graph_get(ig_id, {"fields": "username,followers_count,media_count"}, token)
    if "error" in prof:
        return {"error": prof["error"].get("message", "token error")}

    media = _graph_get(f"{ig_id}/media", {
        "fields": "id,caption,media_type,media_product_type,timestamp,permalink,"
                  "like_count,comments_count",
        "limit": "12",
    }, token)
    posts = media.get("data", []) if "error" not in media else []

    for p in posts[:8]:
        is_reel = p.get("media_product_type") == "REELS" or p.get("media_type") == "VIDEO"
        # 'views' replaces the DEPRECATED 'plays'/'impressions' metrics.
        metrics = "reach,saved,shares,total_interactions" + (",views" if is_reel else "")
        ins = _graph_get(f"{p['id']}/insights", {"metric": metrics}, token)
        vals = {}
        for m in ins.get("data", []):
            try:
                vals[m["name"]] = m["values"][0]["value"]
            except (KeyError, IndexError):
                pass
        p["_insights"] = vals

    return {"profile": prof, "posts": posts}


def _summarize(ov: dict) -> str:
    prof = ov["profile"]
    posts = ov["posts"]
    uname = prof.get("username", "your account")
    foll = prof.get("followers_count")
    head = (f"📸 @{uname} — {foll:,} followers · {prof.get('media_count', '?')} posts"
            if isinstance(foll, int)
            else f"📸 @{uname} — {foll or '?'} followers")
    lines = [head]
    if not posts:
        lines.append("No recent media to analyze yet.")
        return "\n".join(lines)

    def _reach(p):
        return p.get("_insights", {}).get("reach") or p.get("like_count", 0)

    ranked = sorted(posts, key=_reach, reverse=True)
    lines.append("\nTop recent posts (by reach):")
    for p in ranked[:5]:
        ins = p.get("_insights", {})
        kind = "Reel" if (p.get("media_product_type") == "REELS" or p.get("media_type") == "VIDEO") else str(p.get("media_type", "Post")).title()
        cap = (p.get("caption") or "").strip().replace("\n", " ")
        cap = (cap[:40] + "…") if len(cap) > 40 else cap
        bits = []
        if ins.get("reach") is not None:
            bits.append(f"{ins['reach']:,} reach")
        if ins.get("views") is not None:
            bits.append(f"{ins['views']:,} views")
        if ins.get("saved") is not None:
            bits.append(f"{ins['saved']} saves")
        if ins.get("shares") is not None:
            bits.append(f"{ins['shares']} shares")
        bits.append(f"{p.get('like_count', 0)} likes")
        lines.append(f"  • {kind}: {cap or '(no caption)'} — " + ", ".join(bits))

    reels = [p for p in posts if p.get("media_product_type") == "REELS" or p.get("media_type") == "VIDEO"]
    if reels:
        avg_reel = sum((p.get("_insights", {}).get("reach") or 0) for p in reels) / len(reels)
        others = [p for p in posts if p not in reels]
        avg_other = (sum((p.get("_insights", {}).get("reach") or 0) for p in others) / len(others)) if others else 0
        if avg_reel and avg_other and avg_reel > avg_other * 1.2:
            lines.append(f"\n💡 Your Reels out-reach your other posts (~{avg_reel:,.0f} vs {avg_other:,.0f}). Lean into Reels.")
    lines.append("\nSay “reel ideas” and I'll turn this into a shoot plan.")
    return "\n".join(lines)


# ---- token auto-refresh (best-effort, keeps the 60-day token alive) -------- #

def _store_token(token: str) -> bool:
    try:
        r = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", TOKEN_SERVICE,
             "-a", TOKEN_ACCOUNT, "-w", token],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _refresh_if_due() -> str:
    """Refresh the long-lived token if it's been > REFRESH_AFTER_DAYS. Returns a
    status string for logging. Best-effort; never raises."""
    token = _keychain_secret(TOKEN_SERVICE, TOKEN_ACCOUNT)
    if not token:
        return "no token"
    try:
        state = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        state = {}
    last = float(state.get("last_refresh", 0.0))
    now = time.time()
    if last and (now - last) < REFRESH_AFTER_DAYS * 86400:
        return "not due"
    data = _graph_get_abs(f"{GRAPH_BASE}/refresh_access_token",
                          {"grant_type": "ig_refresh_token", "access_token": token})
    new = data.get("access_token")
    if not new:
        return f"refresh failed: {data.get('error', {}).get('message', 'no token returned')}"
    if not _store_token(new):
        return "refresh got token but Keychain store failed"
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(STATE_PATH.parent), prefix=".ig.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump({"last_refresh": now}, f)
    os.replace(tmp, str(STATE_PATH))
    return "refreshed"


class InstagramPlugin(Plugin):
    name = "instagram"
    intents = ("instagram", "igstats", "iginsights")
    description = (
        "Read your Instagram performance via the official Instagram API —"
        " followers, reach, and your top reels/posts — for data-grounded growth"
        " advice. Read-only; token in Keychain, never chat."
    )
    timeout = 60.0

    def catalog_entries(self) -> list[dict]:
        # Advertise ONE line. `igstats` and `iginsights` are pure aliases:
        # handle() fetches the same overview and prints the same summary
        # whichever one the router picked. Both stay in `intents` and stay
        # dispatchable.
        return [{"intent": "instagram", "description": self.description}]

    async def startup(self, ctx: Context) -> None:
        # Daily best-effort token refresh so the 60-day token never lapses.
        if ctx.scheduler is None:
            return
        # No token means nothing to refresh: register no job at all rather than
        # waking a no-op every 24h on an unconfigured install. The Keychain
        # read is local (a `security` subprocess), never a network call.
        try:
            token = await ctx.tasks.run_sync(
                _keychain_secret, TOKEN_SERVICE, TOKEN_ACCOUNT)
        except Exception as e:  # noqa: BLE001 — a Keychain hiccup never blocks boot
            _log.info("instagram: keychain check failed (%s) — no refresh job", e)
            return
        if not token:
            _log.info("instagram: no token in Keychain — refresh job not registered")
            return

        async def _job() -> None:
            try:
                status = await ctx.tasks.run_sync(_refresh_if_due)
                if status not in ("not due", "no token"):
                    _log.info("instagram token refresh: %s", status)
            except Exception as e:  # noqa: BLE001 — never crash the loop
                _log.warning("instagram token refresh failed: %s", e)

        ctx.scheduler.register("instagram_token_refresh", _job, every_hours=24)

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        cfg = _cfg(ctx)
        token = _keychain_secret(TOKEN_SERVICE, TOKEN_ACCOUNT)
        if not token:
            # Unconfigured: the walkthrough, and not one outbound request.
            return Reply(text=_setup_text(_handle(cfg)))

        ig_id, err = await ctx.tasks.run_sync(_resolve_ig_id, token, str(cfg.get("ig_user_id") or ""))
        if err:
            hint = " (your token may have expired — regenerate it and re-store it in Keychain)" if any(w in err.lower() for w in ("token", "session", "oauth", "expired")) else ""
            return Reply(text=f"Couldn't reach your Instagram account: {err}{hint}")

        ov = await ctx.tasks.run_sync(_fetch_overview, token, ig_id)
        if "error" in ov:
            return Reply(text=f"Instagram API error: {ov['error']} — if that's an auth error, refresh your token and re-store it in Keychain.")
        return Reply(text=_summarize(ov))
