"""weeklypost — weekly LinkedIn ship-log draft, iMessaged to the owner for review.

Once a week (daily 6pm job, debounced to every ~6.5 days via an atomic state
file) Ymir reads the Ymir repo's git log since the last post, summarizes the
commit subjects, and asks the brain for ONE LinkedIn post in the owner's
first-person student-builder voice. The draft is texted to the self-chat with
a "review, edit, post" header. The same draft is available on demand via the
"weeklypost" intent ("draft my weekly post"), which skips the debounce.

DRAFT-ONLY — a hard rule: Ymir never logs into, automates, or posts to
LinkedIn (same ToS/ban-risk boundary career.py documents). It only writes
copy; the owner pastes it in himself.

config.json extras block:
    "weeklypost": {
        "enabled": true,   // default true — omitting the block still runs
        "hour": 18         // local hour the daily debounced job fires
    }
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from typing import Any, Callable

from .. import log
from ..config import DATA, ROOT
from ..events import Message, Reply
from .base import Context, Plugin

_log = log.get("plugins.weeklypost")

STATE_PATH = DATA / "weeklypost.state.json"

# A "week" for debounce purposes: the daily job no-ops until at least this
# long has passed since last_sent_ts. 6.5 days (not 7.0) so a slightly-early
# scheduler tick can't slip the cadence by a full extra day.
DEBOUNCE_S = 6.5 * 86400

# Defensive caps on the gathered git log — the brain gets subjects, not diffs.
MAX_COMMITS = 100
MAX_LOG_CHARS = 4000
GIT_TIMEOUT_S = 60

DEFAULT_HOUR = 18

_HEADER = "📬 Weekly LinkedIn draft. Review, edit, post:"

# The drafting frame. One brain.chat call, output is the post text and nothing
# else — the whole reply gets pasted into LinkedIn as-is after the owner edits.
_SYSTEM = (
    "You are ghost-writing a LinkedIn post for Alikhan. He is a Belmont"
    " University CS student building Ymir in public, and he posts a weekly"
    " ship log. Ymir is a self-hosted agentic-AI daemon (agent kernel,"
    " MLFQ-style scheduler, iMessage + web transports, ~37 plugins, runs on"
    " Claude).\n"
    "Write in HIS first-person voice: a student builder plainly telling"
    " people what he shipped this week. Short declarative sentences."
    " Concrete technical nouns. A little raw is good; AI-polished prose is"
    " not. Zero corporate polish.\n"
    "Rules:\n"
    "- 80 to 150 words.\n"
    "- Lead with the single most interesting thing shipped.\n"
    "- Name the REAL systems and changes in the commit log (e.g. the"
    " scheduler, the agent kernel, an iCloud crash-consistency fix, a new"
    " plugin). Say what each one does or why it was hard. Never invent work"
    " that is not in the log; never inflate a small fix into a milestone.\n"
    "- ZERO em dashes. Do not use the em dash character anywhere in the post."
    " Use a period, comma, or parentheses instead.\n"
    "- BANNED phrases: 'thrilled to announce', 'excited to share',"
    " 'game-changer', 'game changing', 'journey', 'leveraging', 'seamlessly',"
    " 'passionate', 'at the intersection of', 'delve'. Same for every hype"
    " cliche of that species.\n"
    "- No perfectly-parallel triadic sentences ('X. Y. Z.' constructions with"
    " matching rhythm). That cadence reads as AI. Vary sentence length.\n"
    "- At most 2 hashtags, only at the end. At most one emoji, or none.\n"
    "- End with ONE short line inviting discussion: a real question about the"
    " work. Never bait for likes.\n"
    "- Output NOTHING but the post text: no preamble, no quotes around it,"
    " no commentary, no word count."
)


# --------------------------------------------------------------------------- #
# state — atomic temp+replace JSON in DATA/
# --------------------------------------------------------------------------- #

def _load_state() -> dict[str, Any]:
    """Read weeklypost.state.json; {} on any error (missing/corrupt)."""
    try:
        raw = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    """Atomically persist state (temp file + os.replace) — crash-safe."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(STATE_PATH.parent), prefix=".weeklypost.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, str(STATE_PATH))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _mark_sent(head: str) -> None:
    """Record a successful send: now + the commit the log was drafted up to."""
    state = _load_state()
    state["last_sent_ts"] = time.time()
    state["last_seen_commit"] = head
    _save_state(state)


# --------------------------------------------------------------------------- #
# gather — the week's commit subjects from the Ymir repo (blocking; run_sync)
# --------------------------------------------------------------------------- #

def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-200:]}")
    return proc.stdout


def _gather_week(since_ts: float | None) -> tuple[str, str]:
    """(commit-subject summary, HEAD short hash) since the last post.

    since_ts None/0 → a plain 7-day window. Merge commits are kept — their
    subjects ("Merge feat/x: ...") are how landed branches show up. Output is
    capped defensively so a huge backlog can't blow up the prompt.
    """
    if since_ts:
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(since_ts))
    else:
        since = "7 days ago"
    out = _git(
        "log", f"--since={since}", f"--max-count={MAX_COMMITS}",
        "--pretty=format:%h %s",
    )
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return "", ""
    head = ""
    try:
        head = _git("rev-parse", "--short", "HEAD").strip()
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pass  # head is bookkeeping only — never block the draft on it
    summary = "\n".join(lines)
    if len(summary) > MAX_LOG_CHARS:
        summary = summary[:MAX_LOG_CHARS].rsplit("\n", 1)[0] + "\n… (log truncated)"
    return summary, head


def _prompt(summary: str) -> str:
    today = time.strftime("%B %d, %Y")
    return (
        f"Today is {today}. Commit subjects from my week of building Ymir,"
        f" newest first:\n\n{summary}\n\n"
        "Write this week's LinkedIn ship-log post from these commits."
    )


# --------------------------------------------------------------------------- #
# plugin
# --------------------------------------------------------------------------- #

class WeeklyPostPlugin(Plugin):
    name = "weeklypost"
    intents = ("weeklypost",)
    description = (
        "Weekly LinkedIn ship-log DRAFT. Turns this week's Ymir git commits"
        " into a ready-to-paste LinkedIn post for your review. Never posts"
        " anywhere itself (\"draft my weekly post\", \"weekly ship log\")."
    )
    timeout = 300.0

    @staticmethod
    def _cfg(ctx: Context) -> dict:
        cfg = ctx.extras.get("weeklypost", {})
        return cfg if isinstance(cfg, dict) else {}

    async def _gather(self, ctx: Context) -> tuple[str, str]:
        """(summary, head) — best-effort; ("", "") when git has nothing/fails."""
        state = await ctx.tasks.run_sync(_load_state)
        since = float(state.get("last_sent_ts") or 0) or None
        try:
            return await ctx.tasks.run_sync(_gather_week, since)
        except Exception as e:  # noqa: BLE001 — a broken git must not crash a job
            _log.warning("weeklypost: git gather failed: %s", e)
            return "", ""

    async def _compose(self, ctx: Context, summary: str) -> str:
        """One brain.chat call → the post text, or "" on failure."""
        try:
            draft = await ctx.brain.chat(_prompt(summary), system=_SYSTEM, max_tokens=700)
        except Exception as e:  # noqa: BLE001
            _log.warning("weeklypost: draft failed: %s", e)
            return ""
        draft = (draft or "").strip()
        return "" if draft == "(no reply)" else draft

    # ------------------------------------------------------------------ #
    # scheduled path — daily at `hour`, debounced to ~weekly
    # ------------------------------------------------------------------ #

    def _make_job(self, ctx: Context, chat_id: str, now: Callable[[], float] = time.time):
        async def job() -> None:
            try:
                state = await ctx.tasks.run_sync(_load_state)
                last = float(state.get("last_sent_ts") or 0)
                if now() - last < DEBOUNCE_S:
                    return  # not a week yet — the daily tick no-ops
                summary, head = await self._gather(ctx)
                if not summary:
                    _log.info("weeklypost: no commits in window, retrying tomorrow")
                    return
                draft = await self._compose(ctx, summary)
                if not draft:
                    # State untouched → the daily job retries tomorrow.
                    _log.warning("weeklypost: no draft produced, retrying tomorrow")
                    return
                await ctx.notify(chat_id, Reply(text=_HEADER + "\n\n" + draft))
                await ctx.tasks.run_sync(_mark_sent, head)
            except Exception:  # noqa: BLE001 — job bodies are best-effort
                _log.exception("weeklypost job failed")

        return job

    async def startup(self, ctx: Context) -> None:
        cfg = self._cfg(ctx)
        # Default ENABLED: the owner asked for this — no config block needed.
        if not cfg.get("enabled", True):
            _log.info("weeklypost disabled, so job not registered")
            return
        chat_id = ctx.config.imessage.chat_identifier
        if not chat_id or ctx.scheduler is None:
            _log.info("weeklypost: no chat_identifier or scheduler, so job not registered")
            return
        try:
            hour = int(cfg.get("hour", DEFAULT_HOUR))
        except (TypeError, ValueError):
            hour = DEFAULT_HOUR
        ctx.scheduler.register("weeklypost_weekly", self._make_job(ctx, chat_id), at_hour=hour)
        _log.info("weeklypost job registered %s", log.kv(hour=hour))

    # ------------------------------------------------------------------ #
    # on-demand path — "draft my weekly post" ignores the debounce
    # ------------------------------------------------------------------ #

    async def handle(self, msg: Message, params: dict, ctx: Context) -> Reply:
        summary, head = await self._gather(ctx)
        if not summary:
            return Reply(text=(
                "Nothing to draft. No commits in the Ymir log since the last"
                " post, or git was unreachable. Ship something first."
            ))
        draft = await self._compose(ctx, summary)
        if not draft:
            return Reply(text="Couldn't draft the post right now. Try again in a minute.")
        await ctx.tasks.run_sync(_mark_sent, head)
        return Reply(text=_HEADER + "\n\n" + draft)
