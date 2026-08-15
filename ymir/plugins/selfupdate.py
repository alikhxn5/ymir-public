"""Self-update — Ymir pulls its own new code from GitHub, gated.

Two entry points, and the difference between them is the security posture:

  * **check** (typed, and once a day on a schedule) — `git fetch` +
    `HEAD..origin/main`, then *report*. The scheduled check NOTIFIES ONLY and
    can never apply anything. Auto-applying whatever appears on a remote would
    turn a compromised GitHub account (or a hijacked DNS answer, or a stolen
    token) into remote code execution on this Mac, unattended, at 9am. So the
    daily job's entire authority is one iMessage.
  * **apply** ("update now") — a consequential action: the incoming commits are
    rendered as a dry-run preview and then put through the existing fail-closed
    approval gate (`kernel.planner.confirm` → `Approvals.ask`; silence = no).
    Only an explicit YES from the owner starts an update.

The update itself runs in `scripts/selfupdate.sh`, spawned DETACHED, because
step 4 of that script restarts this very daemon — a child in our process group
would be killed halfway through its own update. That script verifies the new
code OFFLINE (compile + unit suite) *before* the service is touched, so a bad
commit costs zero downtime, and rolls back on any failure.

A restarting daemon cannot report its own success, so the script leaves its
outcome in `data/selfupdate_state.json` and `startup()` below reports it on the
next boot.

config.json extras block:
    "selfupdate": {
        "enabled": true,       // register the daily check job
        "check_at_hour": 9     // local hour for the notify-only check
    }
"""

from __future__ import annotations

import json
import re
import subprocess

from .. import log
from ..config import DATA, ROOT
from ..events import Message, Reply
from ..kernel import planner
from ..util import write_json_atomic
from .base import Context, Plugin

_log = log.get("plugins.selfupdate")

#: Written by scripts/selfupdate.sh, read once at boot and then cleared.
STATE = DATA / "selfupdate_state.json"
#: Debounce for the daily notify. Deliberately a SEPARATE file: the script owns
#: STATE and rewrites it wholesale, which would eat a key kept alongside it.
NOTIFIED = DATA / "selfupdate_notified.json"
SCRIPT = ROOT / "scripts" / "selfupdate.sh"

GIT_TIMEOUT_S = 60
MAX_COMMIT_LINES = 20

#: Word-boundary matched so "know"/"snowed" can't be read as "now".
_APPLY_RE = re.compile(r"\b(now|apply|install|upgrade)\b|\bdo it\b", re.I)


def _git(*args: str) -> str:
    """Run git inside the repo root. Raises on a nonzero exit (weeklypost._git)."""
    proc = subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-200:]}")
    return proc.stdout


class SelfUpdatePlugin(Plugin):
    name = "selfupdate"
    intents = ("selfupdate", "update_check")
    description = (
        "Ymir's own code updates from GitHub: check what's new on origin/main "
        "('update check') or apply it with approval ('update now'). It "
        "verifies and rolls back by itself. Use for 'update yourself', "
        "'any new code?'."
    )
    timeout = 120.0

    def catalog_entries(self) -> list[dict]:
        # Two lines, because these two really are different acts. Checking is
        # read-only; applying restarts the daemon on new code and can roll it
        # back. handle() splits them on the same "update now" wording the router
        # sees, so telling them apart in the catalog costs nothing and stops a
        # "what's new?" question from reading as permission to deploy.
        return [
            {"intent": "update_check", "description":
                "Check what is new on origin/main WITHOUT changing anything: "
                "'update check', 'any new code?'."},
            {"intent": "selfupdate", "description":
                "APPLY the pending code update to Ymir itself, with approval "
                "('update now'). It verifies the new build and rolls itself "
                "back if it fails."},
        ]

    # ----------------------------------------------------------------- config
    def _cfg(self, ctx: Context) -> dict:
        c = (getattr(ctx, "extras", None) or {}).get("selfupdate", {}) or {}
        try:
            hour = int(c.get("check_at_hour", 9))
        except (TypeError, ValueError):
            hour = 9
        return {
            "enabled": bool(c.get("enabled", True)),
            "check_at_hour": min(23, max(0, hour)),
        }

    # ------------------------------------------------------------------ state
    @staticmethod
    def _read_state() -> dict:
        try:
            d = json.loads(STATE.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _clear_state() -> None:
        try:
            write_json_atomic(STATE, {})
        except OSError as e:
            _log.warning("could not clear selfupdate state: %s", e)

    @staticmethod
    def _notified_sha() -> str:
        try:
            d = json.loads(NOTIFIED.read_text())
            return str(d.get("sha", "")) if isinstance(d, dict) else ""
        except (OSError, json.JSONDecodeError):
            return ""

    @staticmethod
    def _mark_notified(sha: str) -> None:
        try:
            write_json_atomic(NOTIFIED, {"sha": str(sha)}, indent=1)
        except OSError as e:
            _log.warning("could not persist notify debounce: %s", e)

    # -------------------------------------------------------------------- git
    def _pending(self) -> tuple[list[str], str, str]:
        """(commit one-liners, HEAD sha, origin/main sha) — blocking; run_sync.

        A broken git (no network, no remote, detached HEAD) must never crash a
        scheduled job or a reply, so every failure degrades to "nothing known".
        """
        try:
            _git("fetch", "--quiet", "origin", "main")
            head = _git("rev-parse", "HEAD").strip()
            origin = _git("rev-parse", "origin/main").strip()
            out = _git("log", "--oneline", "--no-decorate", f"{head}..{origin}")
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            return lines, head, origin
        except Exception as e:  # noqa: BLE001 — never raise into a call path
            _log.warning("update check failed: %s", e)
            return [], "", ""

    def _spawn(self, expect: str = "") -> None:
        """Start the updater DETACHED — the codebase's only detached spawn.

        Every other subprocess in Ymir is a blocking `subprocess.run` under
        `ctx.tasks.run_sync`. This one MUST outlive us: step 4 of the script
        restarts this daemon, so a child inside our process group would be
        killed in the middle of its own update, leaving a half-updated tree
        and nobody left to roll it back.

        `expect` pins the exact origin/main commit the owner approved: if the
        remote moved between the approval and this spawn, the script aborts
        rather than land code nobody agreed to.
        """
        subprocess.Popen(
            ["bash", str(SCRIPT), expect] if expect else ["bash", str(SCRIPT)],
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,   # MUST outlive us: step 4 restarts this daemon
        )
        _log.info("spawned detached updater %s", log.kv(expect=expect[:8]))

    # ----------------------------------------------------------------- replies
    @staticmethod
    def _check_text(commits: list[str], head: str, origin: str) -> str:
        if not head:
            return ("⚠️ Couldn't check for updates. Git couldn't reach origin: "
                    "no network, or the remote is down. I changed nothing.")
        if not commits:
            return f"✅ Up to date at {head[:8]}. Nothing new on origin/main."
        shown = commits[:MAX_COMMIT_LINES]
        more = len(commits) - len(shown)
        body = "\n".join(f"  • {c}" for c in shown)
        if more > 0:
            body += f"\n  • (+{more} more)"
        n = len(commits)
        return (f"⬆️ {n} commit{'s' if n != 1 else ''} available "
                f"({head[:8]} → {origin[:8]}):\n{body}\n\n"
                "Say “update now” to apply. I verify first and roll back myself.")

    async def _apply(self, msg: Message, ctx: Context, commits: list[str],
                     head: str, origin: str) -> Reply:
        if not head:
            return Reply(text=self._check_text(commits, head, origin))
        if not commits:
            return Reply(text=f"✅ Already up to date at {head[:8]}. Nothing to apply.")

        action = planner.Action(
            kind="settings",
            summary=(f"update Ymir from {head[:8]} to {origin[:8]} "
                     f"({len(commits)} commits)"),
            target=str(ROOT),
            details={
                "commits": "; ".join(commits[:6]),
                "verify": "compile + full unit suite run BEFORE any restart",
                "rollback": "automatic on failed tests or failed healthcheck",
                "downtime": "one daemon restart, ~25s",
            },
            reversible=True,
        )
        # planner.confirm renders the dry-run preview and THEN asks the
        # fail-closed gate. Never call approvals.ask directly here.
        ok = await planner.confirm(ctx.approvals, msg.chat_id, action, ctx.notify)
        if not ok:
            return Reply(text="🛑 Cancelled. Nothing updated.")

        await ctx.tasks.run_sync(self._spawn, origin)
        return Reply(text=(
            f"🔄 Updating {head[:8]} → {origin[:8]}. I verify the new code "
            "offline first (compile + tests), so if it's bad nothing restarts "
            "and I roll back. If it's good I restart and report back here in "
            "about a minute."
        ))

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        text = (msg.text or "")
        commits, head, origin = await ctx.tasks.run_sync(self._pending)
        if _APPLY_RE.search(text):
            return await self._apply(msg, ctx, commits, head, origin)
        return Reply(text=self._check_text(commits, head, origin))

    # ----------------------------------------------------------------- startup
    async def startup(self, ctx: Context) -> None:
        chat = getattr(getattr(ctx.config, "imessage", None), "chat_identifier", "")

        # 1) report whatever the detached updater did while we were down. The
        #    script can't do this itself — it exits before this process is
        #    known to be stable.
        st = self._read_state()
        status = str(st.get("status") or "")
        frm, to = str(st.get("from") or ""), str(st.get("to") or "")
        detail = str(st.get("detail") or "")
        text = ""
        if status == "updated":
            text = (f"✅ Updated {frm[:8]} → {to[:8]} and came back healthy.")
        elif status == "rolled_back":
            text = (f"⚠️ Self-update failed. I rolled back to {frm[:8]} "
                    f"(tried {to[:8]}): {detail}")
        elif status in ("pending_verify", "restarting"):
            text = (f"⚠️ A self-update to {to[:8]} stopped mid-flight "
                    f"({status}). I'm running {frm[:8]}-or-later. Say "
                    "'update check' to see where things stand.")
        if text and chat:
            try:
                await ctx.notify(chat, Reply(text=text))
                self._clear_state()
            except Exception as e:  # noqa: BLE001 — a failed report must not
                _log.warning("boot report failed (state kept): %s", e)  # block boot

        # 2) the daily check — NOTIFY ONLY, never apply.
        cfg = self._cfg(ctx)
        if not cfg["enabled"]:
            _log.info("selfupdate daily check disabled by config")
            return
        if ctx.scheduler is None:
            return

        async def job() -> None:
            try:
                commits, head, origin = await ctx.tasks.run_sync(self._pending)
                if not commits or not origin:
                    return
                if self._notified_sha() == origin:
                    return   # already told him about exactly this head
                # Debounce is persisted BEFORE the notify (soundcloud_watch
                # convention): a crash between the two costs one missed
                # message, never an every-day repeat of the same one.
                self._mark_notified(origin)
                if not chat:
                    return
                await ctx.notify(chat, Reply(text=(
                    f"⬆️ {len(commits)} new commit"
                    f"{'s' if len(commits) != 1 else ''} on origin/main "
                    f"({head[:8]} → {origin[:8]}). Say “update now” if you want "
                    "them. I never apply updates on my own."
                )))
            except Exception as e:  # noqa: BLE001 — never crash the scheduler
                _log.warning("daily update check failed: %s", e)

        ctx.scheduler.register("update_check", job, at_hour=cfg["check_at_hour"])
